"""The desk: settings, keys, tasks and the event log, as plain files.

Layout (everything under one directory):

    settings.json        settings: the principal's on the web page, the lanes the coordinator's (hansa lane)
    secrets/<name>.key   provider keys; written by the page, never shown
    lanes/<lane>/brief.md  standing instructions sent to every worker in a lane
    tasks/<id>/          task.md, meta.json, result.md, and what its processes wrote, keys removed
    worktrees/<lane>/    one git worktree per lane
    notes/               the coordinator's own notes, kept past a cleared session; it writes there without asking
    notes/PROJECT.md     the project's own rules, loaded with the card (it imports them); hansa never writes it after init
    events.jsonl         append-only record of everything that happened
    .hansa/settings-history.jsonl  append-only settings changes, with keys withheld (hansa explain history)
    asks.json            the principal's to-dos (hansa ask)
    PAUSED               present = no new work starts (holds the reason)
    statusline.json      what hansa serve last counted, for the status line of the coordinator's session (plugin.py)
    .hansa/                 runtime state: provider cooling, heartbeat, web token and port, and runs/<id>/
                         (what a task's processes write, until hansa publishes it without keys);
                         releases.json and releases/<id>.log (hansa release: the requests, the
                         principal's answers, and each release's output without keys); on Linux
                         tmp/<run>/ (the TMPDIR of a lane's setup, check or merge check, while it runs)
"""
from __future__ import annotations

import contextlib
import copy
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets as _secrets
import shlex
import shutil
import site
import stat
import string
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from . import outside, without_session
from .states import STARTED, UNFINISHED, awaiting_review, task_uses_lane

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
ANSWER_WORDS = ("yes", "no")  # hansa release yes|no ID CODE is an answer, so no lane takes these names


def answer_name(name) -> bool:
    return isinstance(name, str) and name.strip().lower() in ANSWER_WORDS


def answer_names(old: dict, new: dict) -> list:
    """A lane newly named yes or no (any case): refused; one a desk had before is left for the principal to remove."""
    had = old.get("lanes") if isinstance(old.get("lanes"), dict) else {}
    lanes = new.get("lanes") if isinstance(new.get("lanes"), dict) else {}
    return [f"lane {n}: yes and no (in any case) are not lane names, as hansa release yes|no ID CODE answers a "
            "release" for n in lanes if answer_name(n) and n not in had]


ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")  # either case: npm_config_cache and http_proxy are ordinary names
# A host a lane's workers may reach during a task: registry.npmjs.org, *.pypi.org, localhost:3000
LABEL = r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOST = re.compile(rf"^(\*\.)?{LABEL}(\.{LABEL})*(:(?P<port>[0-9]{{1,5}}))?$")
MAX_HOSTS = 50
MAX_WRITE = 20
# Characters a folder the coordinator is let read may not have in its path: it goes into a permission rule,
# Edit(//path/**), where these mean something else
# and the backslash, which a pattern reads as "take the next character as it is"
RULE_BREAKERS = "()[]{}*?\\"
MAX_DENY = 50
MAX_WORDS = 200  # the words no release may send out (release_forbidden)
MAX_MAILBOX_ALLOW = 500
# The project's own rules, the coordinator's and the principal's to keep: the card imports it (@notes/PROJECT.md),
# so Claude Code loads it with the card at every start, after /clear and after compaction. hansa makes it once, at
# hansa init, and rewrites it only when asked (hansa notes archive). A missing one loads nothing and stops nothing.
PROJECT_FILE = "notes/PROJECT.md"
PROJECT_INTRO = ("<!-- This project's own rules for the coordinator: how it builds, what may never go out, who "
                 "decides what. Loaded with the card at every start; hansa changes this file only for hansa notes archive. "
                 "Keep it short. -->\n")
# Past this, hansa status says the file is long: it is part of the conversation's first message, so every turn
# rereads it. 8 KB is some 2,000 tokens, about the 200 lines Claude Code itself advises a memory file to stay under
PROJECT_LONG = 8 * 1024
# The entries of workers_may_not_read the coordinator added (hansa hide), each with who and when: {entry: {by, at}}.
# An entry without one is the principal's, saved on the page. The coordinator only adds; the principal removes
HIDDEN_BY = "workers_may_not_read_added"
# The events that may call for an alert to the principal (alert.from_event)
ALERTED = ("release_asked", "release_waits", "release_ended", "release_void", "release_forbidden", "release_stopped",
           "ask", "sandbox_held", "sandbox_ready", "disk_low", "disk_ok", "provider_credit", "provider_model")
# What the principal's list of releases without asking records of each lane's release target, as the page saves
# it: {lane, target, repo, base, command, watch?, after, fixed?, outside?, push_to, push_config, release_files}
# (outside: named outside files and hashes; push_to and push_config: where git push sends from the repository,
# push_record;
# after: the target it must follow, "" for none; fixed: "yes"
# for a target that runs from a fixed checkout, left out for one that runs in the repository); a target goes out without asking only while it still has
# all of them. An entry saved before targets had names holds {lane, repo, base, release}: the lane's unnamed target
# and its command; an entry without after or fixed counts only for a target that must follow none and runs in the
# repository
# release_files: the entries of every lane that merges into the same repository and base, sorted and joined by
# spaces (shared_release_files); a tick lapses when one of them is taken out, not when one is added
LISTED_AS = ("repo", "base", "command", "watch", "after", "fixed", "push_config", "release_files")
LISTED_KEYS = ("lane", "target", *LISTED_AS, "release", "outside", "push_to")
MAX_TARGETS = 20  # named release targets on one lane
MAX_RELEASE_FILES = 100  # paths or globs on one lane's release_files
MAX_LISTED_FILES = 1_000_000  # characters of the release_files a tick records, every lane on its base together
# a lane's forms for the messages hansa writes into its repository; unset, hansa's own (task_message, merge_message)
MESSAGE_FIELDS = ("commit_message", "merge_message")
MESSAGE_PLACES = "{task}, {title} and {lane}"
MAX_MESSAGE = 200
# the author and committer of the commits hansa makes for a lane: the lane's identity, else the repository's own
# user.name and user.email (its local config), else hansa's own (run.lane_identity)
HANSA_IDENTITY = ("hansa", "hansa@localhost")
MAX_IDENTITY = 200
RETRY_OF = " (retry of t"  # what hansa retry adds to a task's title
# Files and folders under the home folder of the user hansa runs as that no worker command may read: logins,
# keys and tokens for other services, browsing data and messages. Nothing a build or test tool needs to read
# (not .gitconfig, .m2, .gradle, .cargo/config.toml, .npm); a name that does not exist costs nothing. The
# desk's own secrets/ and .hansa/, every provider's Claude Code folder, ~/.claude and the principal's own list
# (workers_may_not_read) are added per run (run.lane_sandbox); no lane's write list and no folder the
# coordinator is let read may reach any of them. For every system:
HOME_SECRETS = (
    ".ssh", ".aws", ".config/gh", ".claude.json", ".netrc", ".gnupg", ".docker", ".kube", ".npmrc", ".pypirc",
    # Teleport
    ".tsh", ".tbot",
    # other AI tools (.config/anthropic: the settings and keys of Anthropic's own command-line tools)
    ".codex", ".gemini", ".cursor", ".grok", ".qwen", ".continue", ".codeium", ".windsurf", ".aider",
    ".config/github-copilot", ".config/opencode", ".local/share/opencode", ".config/goose", ".config/openai",
    ".openai", ".anthropic", ".config/anthropic", ".cache/huggingface/token", ".huggingface/token", ".kaggle", ".config/kaggle",
    # cloud and hosting tools
    ".config/gcloud", ".azure", ".oci", ".config/doctl", ".config/hcloud", ".config/scw", ".config/linode-cli",
    ".aliyun", ".tccli", ".bluemix", ".fly", ".config/flyctl", ".config/netlify", ".config/vercel",
    ".local/share/com.vercel.cli", ".wrangler", ".config/.wrangler", ".config/heroku", ".railway", ".config/stripe",
    ".config/configstore/firebase-tools.json", ".s3cfg", ".boto", ".config/rclone", ".databrickscfg",
    ".config/snowflake", ".snowsql", ".pulumi/credentials.json", ".terraform.d", ".terraformrc", ".vault-token",
    ".config/sops", ".config/age", ".ngrok2", ".config/ngrok", ".sentryclirc", ".config/helm/registry",
    ".config/containers/auth.json", ".config/tailscale", ".puppetlabs/token", ".chef",
    # git and registry credentials
    ".git-credentials", ".config/git/credentials", ".cargo/credentials", ".cargo/credentials.toml",
    ".gem/credentials", ".config/hub", ".config/glab-cli", ".config/tea", ".composer/auth.json",
    ".config/composer/auth.json", ".pub-cache/credentials.json", ".config/dart/pub-credentials.json",
    ".sbt/.credentials", ".ivy2/.credentials", ".config/pypoetry/auth.toml", ".subversion/auth",
    # Maven's master password, which unlocks the passwords settings.xml holds encrypted (settings.xml itself and
    # ~/.gradle/gradle.properties also hold mirrors and proxies a build needs: the principal lists them if not)
    ".m2/settings-security.xml",
    # proxy clients' settings: they hold the proxy's server passwords or subscription links
    ".config/clash", ".config/clash.meta", ".config/mihomo", ".config/clash-verge",
    ".config/io.github.clash-verge-rev.clash-verge-rev", ".config/sing-box", ".config/v2ray", ".config/xray",
    ".config/nekoray",
    # databases' saved passwords
    ".pgpass", ".my.cnf", ".mylogin.cnf",
    # password stores and keyrings
    ".password-store", ".local/share/keyrings", ".gnome2/keyrings", ".local/share/kwalletd", ".config/op",
    ".config/1Password", ".config/Bitwarden", ".config/Bitwarden CLI", ".config/rbw", ".local/share/rbw",
    ".local/share/gopass", ".config/keepassxc", ".config/keybase", ".local/share/keybase",
    # browsers' profiles, mail and messages (Linux)
    ".mozilla", ".config/google-chrome", ".config/google-chrome-beta", ".config/chromium", ".config/BraveSoftware",
    ".config/microsoft-edge", ".config/vivaldi", ".config/opera", ".librewolf", ".zen", "snap/firefox",
    "snap/chromium", ".thunderbird", ".config/Claude", ".config/Slack", ".config/discord", ".config/Signal",
    ".local/share/TelegramDesktop", ".config/filezilla",
    # shell and REPL histories
    ".bash_history", ".zsh_history", ".zhistory", ".histfile", ".sh_history", ".zsh_sessions", ".bash_sessions",
    ".local/share/fish/fish_history", ".local/share/atuin", ".python_history", ".psql_history", ".mysql_history",
    ".sqlite_history", ".node_repl_history", ".irb_history", ".pry_history", ".rediscli_history", ".dbshell",
    ".mongodb", ".scala_history", ".Rhistory", ".lesshst")
# For macOS only: the keychains, cookies, the Claude desktop app's data, browsers' profiles, messages, mail
# and proxy clients' settings (server passwords, subscription links)
MAC_SECRETS = (
    "Library/Keychains", "Library/Cookies", "Library/HTTPStorages", "Library/Accounts",
    "Library/Application Support/com.apple.TCC", "Library/Application Support/Claude",
    "Library/Application Support/Google/Chrome", "Library/Application Support/Google/Chrome Beta",
    "Library/Application Support/Google/Chrome Canary", "Library/Application Support/Chromium",
    "Library/Application Support/BraveSoftware", "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Arc", "Library/Application Support/Firefox", "Library/Application Support/Vivaldi",
    "Library/Application Support/com.operasoftware.Opera", "Library/Application Support/zen",
    "Library/Safari", "Library/Containers/com.apple.Safari", "Library/Messages", "Library/Mail",
    "Library/Containers/com.apple.mail", "Library/Group Containers/group.com.apple.notes", "Library/Thunderbird",
    "Library/Application Support/Slack", "Library/Application Support/discord", "Library/Application Support/Signal",
    "Library/Application Support/Telegram Desktop", "Library/Group Containers/group.net.whatsapp.WhatsApp.shared",
    "Library/Application Support/1Password", "Library/Group Containers/2BUA8C4S2C.com.1password",
    "Library/Application Support/Bitwarden", "Library/Application Support/Bitwarden CLI",
    "Library/Application Support/Keybase", "Library/Application Support/rclone",
    "Library/Application Support/com.vercel.cli", "Library/Application Support/pypoetry/auth.toml",
    "Library/Application Support/io.github.clash-verge-rev.clash-verge-rev",
    "Library/Application Support/com.nssurge.surge-mac", "Library/Application Support/clash-verge")
BUILT_IN_KINDS = ("subscription", "compatible")  # the kinds whose runs are Claude Code itself
# None marks a required Codex field. Optional defaults are copied when settings are loaded or saved.
CODEX_FIELDS = {"codex_path": None, "codex_home": None, "ca_file": "", "web_search": "disabled",
                "disabled_features": ["apps", "plugins", "browser_use", "computer_use", "image_generation",
                                      "multi_agent", "hooks"]}
# The Antigravity adapter's fields (contrib/antigravity): the path of agy and the folder kept for workers, which the
# adapter makes agy's HOME (agy keeps its sign-in in $HOME/.gemini and has no option for another place). Both required.
ANTIGRAVITY_FIELDS = {"antigravity_path": None, "antigravity_home": None}
# The adapter kinds: a provider of one runs a program in place of claude. Every adapter kind has no key (save_key
# refuses one, a saved one is cleared when the entry becomes the kind) and cannot be the coordinator's provider.
# An entry: fields, its fields and their defaults (None: required); problems(name, pv, s, root), the kind's own
# checks of its fields; env_prefix, the names a lane's env may not set; home_field, the field naming its sign-in
# folder, which workers are kept from and no write list may open; home_label, that folder's name in a message;
# program and program_env, its program (program_candidates: program_env first) and the payload's suggestion
# (suggestion(s, root), sent as <kind>_suggestion).
ADAPTER_KINDS = {
    "codex": {"fields": CODEX_FIELDS,
              "problems": lambda name, pv, s, root=None: codex_problems(name, pv, s, root),
              "env_prefix": "HANSA_CODEX_", "home_field": "codex_home", "home_label": "Codex home",
              "program": "codex", "program_env": "HANSA_CODEX_BIN",
              "suggestion": lambda s, root=None: codex_suggestion(s, root)},
    "antigravity": {"fields": ANTIGRAVITY_FIELDS,
                    "problems": lambda name, pv, s, root=None: antigravity_problems(name, pv, s, root),
                    "env_prefix": "HANSA_ANTIGRAVITY_", "home_field": "antigravity_home",
                    "home_label": "Antigravity home", "program": "agy", "program_env": "HANSA_ANTIGRAVITY_BIN",
                    "suggestion": lambda s, root=None: antigravity_suggestion(s, root)},
}


def provider_kinds() -> tuple:
    """The kinds a provider may be: the built-in ones, then the adapter kinds (ADAPTER_KINDS), in that order."""
    return (*BUILT_IN_KINDS, *ADAPTER_KINDS)


def adapter_kind(p):
    """The ADAPTER_KINDS entry of a provider entry's kind; None for a built-in or unknown kind, or not an entry."""
    return ADAPTER_KINDS.get(p.get("kind")) if isinstance(p, dict) and isinstance(p.get("kind"), str) else None


def adapter_program(name: str):
    """The ADAPTER_KINDS entry whose program is this one; None when no adapter kind runs it."""
    return next((e for e in ADAPTER_KINDS.values() if e.get("program") == name), None)


PROVIDER_KINDS = provider_kinds()
EFFORTS = ("", "low", "medium", "high", "xhigh", "max")
HELPERS = Path(__file__).with_name("agents")  # the coordinator's shipped helper definitions
HELPER_EFFORT_LINE = re.compile(r"^effort: (.*)$", re.MULTILINE)
# A model name as hansa coordinator gives it to Claude Code (--model, and the helpers' definitions): checked at the
# start, and on save for the coordinator's model and the helpers' (model_name_ok)
MODEL_NAME = re.compile(r"[A-Za-z0-9._:/\[\]][A-Za-z0-9._:/\[\]-]*")


def model_name_ok(name) -> bool:
    """Whether hansa coordinator may give this to Claude Code as a model's name (MODEL_NAME, up to 200 characters)."""
    return isinstance(name, str) and len(name) <= 200 and bool(MODEL_NAME.fullmatch(name))


PRICE_FIELDS = ("in", "out", "cache_read", "cache_write", "cache_write_1h")
MANAGED_ENV = ("CLAUDE_CONFIG_DIR", "HANSA_TASK", "HANSA_RUN")
# A lane's env reaches only what runs in the sandbox (run.in_sandbox, run.env_file): srt, the worker's Claude
# Code and the /bin/sh scripts around a setup or check get hansa's environment. As a second line, what a
# lane's env names is closed to workers, as what hansa's own environment names is, and these names, which
# tell a loader, git, a shell or Claude Code what to run, are not a lane's to set
RUN_ENV_PREFIXES = ("LD_", "DYLD_", "GIT_", "CLAUDE_")
RUN_ENV_NAMES = ("NODE_OPTIONS", "BASH_ENV", "ENV", "SHELL", "ZDOTDIR", "HOME")
# Names sh, bash or zsh keep for themselves, read-only or special: `export UID=0` in the file a worker's Bash
# commands start with (run.env_file) stops the shell, so every command of the lane would fail; zsh's lowercase
# ones are tied to others (path is PATH) or are the shell's own tables.
# Made from the names zsh 5.9 types special or readonly in ${(t)parameters}, bash's `readonly -p` and the names
# bash 5's manual says the shell sets or reads itself, each written as `export NAME=0` in a file sourced by
# /bin/sh, /bin/bash and /bin/zsh: here are every name that stops one of them, every read-only one, and those the
# shell sets for itself and reads each line with (IFS, PWD, BASHOPTS...); the rest (PATH, LANG, TERM, HISTSIZE,
# PS1...) are ordinary values a lane may set
SHELL_ENV_NAMES = (
    "_", "aliases", "ARGC", "argv", "BASH_ALIASES", "BASH_ARGC", "BASH_ARGV", "BASH_ARGV0", "BASH_CMDS",
    "BASH_COMMAND", "BASH_LINENO", "BASH_REMATCH", "BASH_SOURCE", "BASH_SUBSHELL", "BASH_VERSINFO",
    "BASH_VERSION", "BASHOPTS", "BASHPID", "builtins", "cdpath", "commands", "dirstack", "dis_aliases",
    "dis_builtins", "dis_functions", "dis_functions_source", "dis_galiases", "dis_patchars", "dis_reswords",
    "dis_saliases", "EGID", "EPOCHREALTIME", "EPOCHSECONDS", "ERRNO", "EUID", "fignore", "fpath", "funcfiletrace",
    "FUNCNAME", "funcsourcetrace", "funcstack", "functions", "functions_source", "functrace", "galiases", "GID",
    "GROUPS", "HISTCMD", "history", "historywords", "IFS", "jobdirs", "jobstates", "jobtexts", "keymaps",
    "LINENO", "mailpath", "manpath", "module_path", "modules", "nameddirs", "OLDPWD", "OPTARG", "OPTIND",
    "options", "parameters", "patchars", "path", "PIPESTATUS", "pipestatus", "PPID", "PS4", "psvar", "PWD",
    "RANDOM", "reswords", "saliases", "SECONDS", "SHELLOPTS", "SHLVL", "signals", "SRANDOM", "status",
    "sysparams", "termcap", "terminfo", "TTYIDLE", "UID", "userdirs", "usergroups", "widgets", "ZSH_ARGZERO",
    "ZSH_EVAL_CONTEXT", "zsh_eval_context", "ZSH_NAME", "ZSH_PATCHLEVEL", "zsh_scheduled_events", "ZSH_SUBSHELL",
    "ZSH_VERSION")
SHELL_ENV_WHY = ("cannot be set for a lane: sh, bash or zsh keeps it for itself (read-only or special), and setting "
                 "it would stop every command of the lane's workers")
RUN_ENV_WHY = ("cannot be set for a lane: it tells a loader, git, a shell or Claude Code what to run; set it inside "
               "the check or setup command instead, where it runs in the sandbox")
# The variables that exist to point a tool in the sandbox at the lane's own folder: what these name may be on
# the lane's write list (docs/sandbox.md names the cache ones)
CACHE_ENV = ("npm_config_cache", "npm_config_store_dir", "PIP_CACHE_DIR", "YARN_CACHE_FOLDER", "CARGO_HOME",
             "GOMODCACHE", "GOCACHE", "GRADLE_USER_HOME", "MAVEN_OPTS", "CCACHE_DIR", "UV_CACHE_DIR",
             "POETRY_CACHE_DIR", "PIPENV_CACHE_DIR", "BUN_INSTALL_CACHE_DIR", "DENO_DIR", "NUGET_PACKAGES",
             "COURSIER_CACHE")
XDG_OPEN = ("XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")

DEFAULT_ALLOW: list = []


def home_secrets(*, shell_startup: bool = True, hansa_state: bool = True) -> tuple:
    """The coordinator keeps shell startup files and has its own rules for the account's state."""
    return (HOME_SECRETS + ((".local/state/hansa",) if hansa_state else ())
            + (HOME_STARTS[0][1] if shell_startup else ()) + (MAC_SECRETS if sys.platform == "darwin" else ()))


def built_in_no_read() -> list:
    """The page shows ~ for the account home and full paths for a separate HOME. A link counts as there."""
    return [{"path": os.path.join(home if i else "~", f), "exists": _name_stat(os.path.join(home, f)) is not None}
            for i, home in enumerate(run_homes()) for f in home_secrets()]


def old_codex_provider(p: dict) -> bool:
    """A compatible provider that reaches Codex through the adapter's made-up address."""
    return p.get("kind") == "compatible" and str(p.get("base_url", "")).rstrip("/") == "http://codex.invalid"


def codex_homes_no_read(s: dict) -> list:
    """The sign-in folders (home_field) of the settings' adapter providers (ADAPTER_KINDS), Codex's homes, which
    every run is kept from (worker_read_denials) but the run of that provider:
    [{"provider": name, "path": the home as set, ~ for the account's home folder}]."""
    home = account_home().rstrip("/")
    out = []
    for name, pv in sorted((s.get("providers") or {}).items()):
        kind = adapter_kind(pv)
        at = pv.get(kind["home_field"]) if kind else None
        if isinstance(at, str) and at.startswith("/"):
            if home and (at == home or at.startswith(home + "/")):
                at = "~" + at[len(home):]
            out.append({"provider": name, "path": at})
    return out


# When the coordinator's session compacts (hansa/plugin.py): idle_at, in tokens, by the coordinator's mod once a turn
# has ended and the session has been idle for a minute (the mod reads it here, in the desk's settings file, and keeps
# the same default and range: hansa/mod/hooks/register.js); working_at, the window hansa gives Claude Code's own
# auto-compact (--autocompact), which takes 100k to 1M
COMPACT_DEFAULTS = {"idle_at": 400_000, "working_at": 550_000}
COMPACT_MOST = {"idle_at": (100_000, 1_000_000), "working_at": (100_000, 1_000_000)}
# The principal's `coordinator` alert (hansa/alert.py): the minutes before it goes out, 0 for off, up to
# COORDINATOR_ALERT_MOST, for each case: no session hears from hansa while something it would post waits; the
# coordinator's session waits on its window (a permission dialog or a question) with something posted to it; a task
# posted to it waits for review while it is idle; API errors keep ending its turns (notify.Turns)
COORDINATOR_ALERT = {"no_session_min": 10, "window_min": 10, "review_min": 120, "turn_min": 30}
COORDINATOR_ALERT_MOST = 1440
COORDINATOR_ALERT_WHAT = {"no_session_min": "the minutes before an alert that no session hears from hansa",
                          "window_min": "the minutes before an alert that the coordinator's session waits on its "
                                        "window",
                          "review_min": "the minutes before an alert that a task waits for review while the "
                                        "coordinator's session is idle",
                          "turn_min": "the minutes before an alert that API errors keep ending the coordinator's "
                                      "turns"}


DEFAULT_COOL_MINUTES = 30
DEFAULT_DISK_FLOOR = 10  # GB
DEFAULT_MEMORY_FLOOR = 2  # GB
MAX_FLOOR = 100000  # GB: a floor past this is a typo
_NO_DEFAULT = object()


@dataclass(frozen=True)
class SettingSpec:
    saved_by: str
    default: object = _NO_DEFAULT
    limits: tuple[int, int] | None = None
    restriction_order: int = 0


# Table order is the order written for a new desk. The restriction order preserves the order of the
# principal-only refusals and the coordinator-only tuple. "either" means neither restriction applies.
# "coordinator_adds" means the principal can add or remove entries on the page and the coordinator can add
# entries with hansa hide. "hansa" means hansa maintains the authorship record. See Desk.save_settings.
SETTING_SPECS = {
    "version": SettingSpec("either", 1),
    # A blank display name uses the last two folders.
    "desk_name": SettingSpec("principal", "", restriction_order=12),
    # Whether a request from outside this machine may save settings and keys. See web.from_outside for how the
    # server checks the Host and proxy headers.
    "settings_from_outside": SettingSpec("principal", False, restriction_order=13),
    "concurrency": SettingSpec("coordinator", 1, limits=(1, 8), restriction_order=2),
    # GB of free space or available memory under which hansa serve starts nothing new. Zero turns the floor off.
    "disk_floor": SettingSpec("coordinator", DEFAULT_DISK_FLOOR, limits=(0, MAX_FLOOR), restriction_order=3),
    "memory_floor": SettingSpec("coordinator", DEFAULT_MEMORY_FLOOR, limits=(0, MAX_FLOOR), restriction_order=4),
    "bench": SettingSpec("coordinator", {"enabled": False, "generation": 0, "build": "absent", "recipe": "",
                                         "acceptance": None, "failure": ""}, restriction_order=5),
    "cool_minutes": SettingSpec("either", DEFAULT_COOL_MINUTES, limits=(1, 1440)),
    "coordinator": SettingSpec("either", {"provider": "claude", "model": "opus", "effort": "max"}),
    # hansa coordinator writes this model into the scout, reviewer and operator definitions at its start, and the
    # coordinator's mod (hansa/mod) starts on it every subagent whose Agent call names no model, from the next one.
    # An empty value uses the coordinator's model.
    "helpers_model": SettingSpec("principal", "", restriction_order=14),
    # Empty keeps each helper's shipped effort. A choice goes out on every subagent's requests from the next one, in
    # a session with the coordinator's mod; the three helpers' definitions carry it too, from the next helper a
    # running coordinator starts once a save rewrote them (cli.refresh_helpers), else at its next start.
    "helpers_effort": SettingSpec("principal", "", restriction_order=15),
    "coordinator_compact": SettingSpec("principal", COMPACT_DEFAULTS, restriction_order=10),
    "coordinator_alert": SettingSpec("principal", COORDINATOR_ALERT, restriction_order=11),
    "providers": SettingSpec("either", {
        "claude": {"kind": "subscription", "model": "opus", "effort": "", "config_dir": ""},
    }),
    "lanes": SettingSpec("coordinator", {}, restriction_order=1),
    # Additional paths no worker, verifier, setup, check or coordinator run may read.
    "workers_may_not_read": SettingSpec("coordinator_adds", []),
    HIDDEN_BY: SettingSpec("hansa"),
    # Release targets that go out without the principal's yes, recorded as the page saved them. A target that
    # no longer matches that record waits for the yes. Empty means every release waits for the yes.
    "releases_without_asking": SettingSpec("principal", [], restriction_order=1),
    # Record direct base commits or require a reason and the principal's yes, even for a ticked target.
    "release_direct": SettingSpec("principal", "record", restriction_order=6),
    # Words or phrases no release may send out, matched without regard to case. A hit in added lines, file
    # names, commit messages or identities refuses the release. A hit in a task title refuses hansa add, and a
    # hit in what a task's merge would bring in refuses the merge.
    "release_forbidden": SettingSpec("principal", [], restriction_order=2),
    "release_forbidden_except": SettingSpec("principal", [], restriction_order=3),
    # Every added line's mailboxes need example domains or the allowlist.
    "release_mailboxes": SettingSpec("principal", False, restriction_order=4),
    "release_mailbox_allow": SettingSpec("principal", [], restriction_order=5),
    # The command hansa runs when something waits for the principal (hansa/alert.py), with when the page saved
    # it. Empty means no alerts.
    "alert": SettingSpec("principal", {"command": ""}, restriction_order=7),
    "alert_language": SettingSpec("principal", restriction_order=8),
    # Push metadata only. Addresses and extra credentials live under secrets/.
    "alert_push": SettingSpec("principal", [], restriction_order=9),
    # US dollars per million tokens. Cache prices default to the usual multiples of the input price when left out.
    "prices": SettingSpec("either", {
        "claude-haiku-4-5": {"in": 1, "out": 5},
        "claude-opus-5": {"in": 5, "out": 25},
    }),
}


def settings_saved_only_by(role: str) -> tuple[str, ...]:
    names = (name for name, spec in SETTING_SPECS.items() if spec.saved_by == role)
    return tuple(sorted(names, key=lambda name: SETTING_SPECS[name].restriction_order))


PRINCIPAL_ONLY = settings_saved_only_by("principal")


def default_settings() -> dict:
    return {name: copy.deepcopy(spec.default) for name, spec in SETTING_SPECS.items() if spec.default is not _NO_DEFAULT}


def compact_settings(s: dict) -> dict:
    """When the coordinator's session compacts, {idle_at, working_at}: the settings', each one missing or out of
    range taken as its default."""
    cc = s.get("coordinator_compact") if isinstance(s.get("coordinator_compact"), dict) else {}
    return {k: cc[k] if _is_int(cc.get(k), *COMPACT_MOST[k]) else v for k, v in COMPACT_DEFAULTS.items()}


def compact_order_problem(new: dict, old: dict | None = None) -> str:
    """Why a save's idle_at, at or above its working_at, is refused: idle compaction would never come. A pair the
    saved settings (old) already hold is not, so settings saved before this rule still load and save. Each figure
    left out is its default; one out of range is validate's to refuse."""
    cc = new.get("coordinator_compact") if isinstance(new, dict) else None
    if not isinstance(cc, dict) or not all(_is_int(v, *COMPACT_MOST.get(k, (1, 0))) for k, v in cc.items()):
        return ""
    at = compact_settings(new)
    if at["idle_at"] < at["working_at"] or (old is not None and compact_settings(old) == at):
        return ""
    return SettingsProblem(f"coordinator_compact: idle_at ({at['idle_at']:,} tokens) must be below working_at "
                           f"({at['working_at']:,}): at or above it, the session is never compacted while idle",
                           "compact_order", **at)


def coordinator_alert_settings(s: dict) -> dict:
    """The minutes of each case of the `coordinator` alert (COORDINATOR_ALERT), 0 for off: the settings', each one
    missing or out of range taken as its default."""
    ca = s.get("coordinator_alert") if isinstance(s.get("coordinator_alert"), dict) else {}
    return {k: ca[k] if _is_int(ca.get(k), 0, COORDINATOR_ALERT_MOST) else v for k, v in COORDINATOR_ALERT.items()}


# A lane's ceilings per task, as a new lane gets them; also what a lane saved without one of them has
LANE_MAX_TURNS = 200
LANE_TIMEOUT_MIN = 240
LANE_MERGE_BATCH = 4
WATCH_TIMEOUT_MIN = 90


@dataclass(frozen=True)
class FieldSpec:
    kind: type
    default: object = None
    limits: tuple[int, int] | None = None
    settable: bool = False
    unset: bool = False
    save_default: bool = True  # False keeps a fallback out of new settings


# Keep the order of the choices in hansa lane set and of the fields written for a new lane.
LANE_FIELD_SPECS = {
    "repo": FieldSpec(str),
    "base": FieldSpec(str, default="main", settable=True),
    "providers": FieldSpec(list, default=["claude"], settable=True),
    "allow": FieldSpec(list, default=DEFAULT_ALLOW, settable=True),
    "network": FieldSpec(list, default=[], settable=True),
    "write": FieldSpec(list, settable=True),
    "env": FieldSpec(dict, default={}, settable=True),
    "check": FieldSpec(str, settable=True),
    "merge_check": FieldSpec(str, settable=True, unset=True),
    "setup": FieldSpec(str, settable=True),
    "release": FieldSpec(str),
    "targets": FieldSpec(dict),
    "release_files": FieldSpec(list, settable=True),
    "max_turns": FieldSpec(int, default=LANE_MAX_TURNS, limits=(1, 1000), settable=True),
    "timeout_min": FieldSpec(int, default=LANE_TIMEOUT_MIN, limits=(1, 1440), settable=True),
    "merge_timeout_min": FieldSpec(int, limits=(1, 1440), settable=True, unset=True),
    "merge_batch": FieldSpec(int, default=LANE_MERGE_BATCH, limits=(1, 10), settable=True, unset=True, save_default=False),
    "merge_lane": FieldSpec(bool, settable=True, unset=True),
    "verify_for": FieldSpec(list, settable=True, unset=True),
    **{name: FieldSpec(str, settable=True, unset=True) for name in MESSAGE_FIELDS},
    "identity": FieldSpec(str, settable=True, unset=True),
}


def default_lane(repo: str, base: str = LANE_FIELD_SPECS["base"].default, providers: list | None = None) -> dict:
    lane = {"repo": repo, **{name: copy.copy(spec.default) for name, spec in LANE_FIELD_SPECS.items()
                           if spec.save_default and spec.default is not None}}
    lane["base"] = base
    lane["providers"] = providers or lane["providers"]
    return lane


TARGET_FIELD_SPECS = {
    "command": FieldSpec(str),
    "timeout_min": FieldSpec(int, limits=(1, 1440)),
    "after": FieldSpec(str),
    "fixed": FieldSpec(bool),
    "after_merge_min": FieldSpec(int, limits=(1, 1440)),
    "about": FieldSpec(str),
    "watch": FieldSpec(str),
    "watch_timeout_min": FieldSpec(int, default=WATCH_TIMEOUT_MIN, limits=(1, 1440), save_default=False),
}
TARGET_FIELDS = tuple(TARGET_FIELD_SPECS)


def now() -> float:
    return round(time.time(), 3)


def mkdir_private(path: Path) -> None:
    """Make each missing folder 0700, leaving existing modes alone. Unlike mkdir(parents=True), this also
    keeps new parents private, so an ordinary group-writable umask cannot expose state or the mod's code."""
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        mkdir_private(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def _private_place(path: Path) -> bool:
    """Whether a new file here is one of hansa's own at a desk: at the desk's top (a folder holding tasks/ and
    .hansa/, as hansa init makes them before settings.json) or inside its .hansa/. Such files are made 0600,
    whatever the umask."""
    parent = path.parent
    if parent.name == ".hansa":
        return True
    try:
        return (parent / "tasks").is_dir() and (parent / ".hansa").is_dir()
    except OSError:
        return False


def _uid() -> int:
    from . import account
    return account.uid()


def _owner(path) -> int:
    from . import account
    return account.owner(path)


def desk_privacy(desk: Desk, *, fix: bool) -> str:
    """Keep other accounts out of a desk: its folder this account's and 0700, its top-level files and .hansa/'s own
    0600 (.hansa/ and the folders right in it 0700). Bounded: neither the lanes' worktrees nor repositories, nor
    deeper into .hansa/. fix=False only looks (hansa status). Returns '' or one sentence of what is left."""
    root = desk.root
    try:
        st = os.stat(root)
    except OSError:
        return ""
    if st.st_uid != _uid() and _uid() != 0:
        return (f"the desk's folder {root} belongs to another account, so hansa cannot make it this account's "
                f"alone: other accounts may read it, or hold its files")
    if fix and stat.S_IMODE(st.st_mode) != 0o700:
        with contextlib.suppress(OSError):
            os.chmod(root, 0o700)
    if fix:
        places = [(root, 0o600, False), (desk.state_dir, 0o600, True)]
        for folder, file_mode, inner in places:
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            for e in entries:
                try:
                    if e.is_symlink():
                        continue
                    lst = e.stat(follow_symlinks=False)
                    if lst.st_uid != _uid():
                        continue
                    want = (0o700 if (inner or e.name == ".hansa") else None) if e.is_dir() else file_mode
                    if want is not None and stat.S_IMODE(lst.st_mode) & 0o077:
                        os.chmod(e.path, want)
                except OSError:
                    continue
    try:
        mode = stat.S_IMODE(os.stat(root).st_mode)
    except OSError:
        return ""
    if mode & 0o077:
        if fix:  # chmod raised nothing, or could not: the volume keeps no modes (some network or external disks)
            return (f"the desk's folder {root} stays mode {mode:04o}: its volume does not keep file modes, so other "
                    "accounts on this machine may read the desk; hansa goes on")
        return (f"the desk's folder {root} is open to other accounts (mode {mode:04o}): hansa serve makes it 0700 when "
                "it starts; if it stays so, its volume does not keep file modes")
    return ""


def json_text(data) -> str:
    # Filesystem bytes represented by surrogates use JSON escapes; ordinary Unicode stays readable.
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8", "backslashreplace").decode("utf-8") + "\n"


def _replace_in_strings(data, old: str, new: str):
    """Parsed JSON with `old` replaced by `new` in every string, the names of objects too, at any depth."""
    if isinstance(data, str):
        return data.replace(old, new)
    if isinstance(data, list):
        return [_replace_in_strings(v, old, new) for v in data]
    if isinstance(data, dict):
        return {k.replace(old, new): _replace_in_strings(v, old, new) for k, v in data.items()}
    return data


def _held_outside_strings(data, key: str) -> bool:
    """Whether parsed JSON holds `key` in a value that is not a string (a number, true, false, null), at any depth."""
    if isinstance(data, list):
        return any(_held_outside_strings(v, key) for v in data)
    if isinstance(data, dict):
        return any(_held_outside_strings(v, key) for v in data.values())
    return not isinstance(data, str) and key in json.dumps(data)


def _write_target(path: Path) -> Path:
    if path.is_symlink():
        try:
            return path.resolve()
        except RuntimeError as e:  # Python 3.9 reports a link loop this way
            raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(path)) from e
    return path


def write_bytes(path: Path, data: bytes, mode: int | None = None, *, follow_symlinks: bool = True) -> None:
    """Replace a file whole; preserve its mode and clean up even when writing or closing fails.

    New files use the caller's mode (otherwise 0666 under the umask). An explicit mode is for keys and
    other private files that hansa already made 0600. The temporary file is on the same filesystem.
    Former in-place writers follow links; callers that already replaced files replace the link itself.
    """
    if follow_symlinks:
        path = _write_target(path)
    if mode is None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError as e:
            if e.errno != errno.ENOENT and not (not follow_symlinks and e.errno == errno.ELOOP):
                raise
            if _private_place(path):  # hansa's own file at a desk's top or in .hansa/
                mode = 0o600
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{_secrets.token_hex(4)}.tmp")
    made = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else mode)
        made = True
        with os.fdopen(fd, "wb") as fh:
            if mode is not None:
                os.fchmod(fh.fileno(), mode)  # the umask must not narrow an existing file's permissions
            fh.write(data)
        os.replace(tmp, path)
    finally:
        if made:
            tmp.unlink(missing_ok=True)


def write_text(path: Path, text: str, mode: int | None = None, *, follow_symlinks: bool = True) -> None:
    write_bytes(path, text.encode("utf-8"), mode, follow_symlinks=follow_symlinks)


def write_json(path: Path, data) -> None:
    write_text(path, json_text(data), follow_symlinks=False)


# Command wrappers define this shell helper so completion files need neither Python nor this module.
WRITE_FILE = r'''write_file() {
  exit_file=$1 exit_links=0
  while [ -L "$exit_file" ]; do
    exit_links=$((exit_links + 1))
    [ "$exit_links" -le 40 ] || return 1
    exit_link=$(readlink "$exit_file") || return 1
    case "$exit_link" in
      /*) exit_file=$exit_link ;;
      *) exit_file=$(dirname "$exit_file")/$exit_link ;;
    esac
  done
  exit_tmp=$(umask 077; mktemp "$exit_file.XXXXXX") || return 1
  if printf '%s\n' "$2" >"$exit_tmp" &&
     { if [ -e "$exit_file" ]; then
         exit_mode=$(stat -c '%a' "$exit_file" 2>/dev/null || stat -f '%Lp' "$exit_file") &&
           chmod "$exit_mode" "$exit_tmp"
       else
         chmod =rw "$exit_tmp"
       fi
     } && mv -f "$exit_tmp" "$exit_file"; then
    return 0
  else
    rm -f "$exit_tmp"
    return 1
  fi
}
'''


def copy_file(src, dst):
    """copy2 for kept evidence, with a whole destination and no leftover temporary on failure."""
    path = _write_target(Path(dst))
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{_secrets.token_hex(4)}.tmp")
    made = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        made = True
        os.close(fd)
        shutil.copy2(src, tmp)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if made:
            tmp.unlink(missing_ok=True)
    return dst


# How long a writer waits for the old lock on the log itself (hansa before the lock moved into .hansa/ took it
# there, for one line at a time) before writing without it; after one such wait, a process only tries it once.
OLD_LOG_LOCK_WAIT = 0.5
_old_lock_held_long = set()


def event_log_lock_path(path: Path) -> Path | None:
    """The lock that guards writes to the desk's events.jsonl: a file inside its .hansa/ (0700), which no other
    account can open, so none can hold it. None for a log already inside .hansa/ (its own lock is safe)."""
    path = Path(path)
    if path.parent.name == ".hansa":
        return None
    return path.parent / ".hansa" / "events.lock"


@contextlib.contextmanager
def event_log_lock(path: Path, fh):
    """Hold the event log's lock around a write to it (fh: the log, open). The lock is .hansa/events.lock; the old
    lock, on the log itself, is also taken when it comes free soon: an older hansa process still running across an
    upgrade (a hansa serve started before it) writes under that one only, so the two never write at once. One held
    longer than OLD_LOG_LOCK_WAIT is no older hansa's (it holds it for one line), but another account's, which may
    have opened the log before the desk became 0700: then hansa writes without it rather than stall."""
    lock_path = event_log_lock_path(path)
    held = None
    if lock_path is not None:
        with contextlib.suppress(FileExistsError):
            lock_path.parent.mkdir(mode=0o700)
        held = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_EX)
            key = str(path)
            until = time.monotonic() + (0 if key in _old_lock_held_long else OLD_LOG_LOCK_WAIT)
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        _old_lock_held_long.add(key)
                        break
                    time.sleep(0.01)
        else:
            fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh, fcntl.LOCK_UN)
        if held is not None:
            os.close(held)


def append_event(path: Path, line: str) -> None:
    """Append one event under the log's lock (event_log_lock). Never truncate: a failed append may leave a partial
    line. A new log is made 0600."""
    data = (line + "\n").encode("utf-8")
    with open(path, "a+b", buffering=0, opener=lambda p, flags: os.open(p, flags, 0o600)) as fh, \
            event_log_lock(path, fh):
        if fh.seek(0, os.SEEK_END):
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                data = b"\n" + data
        # FileIO can return a short write without raising. Hold the lock across the entire line.
        while data:
            written = fh.write(data)
            if not written:
                raise OSError("event append made no progress")
            data = data[written:]


def event_record(line) -> dict | None:
    """Skip damaged JSON, incomplete UTF-8 and non-record lines in every event-log reader."""
    try:
        record = json.loads(line.encode("utf-8") if isinstance(line, str) else line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class DeskRecordError(ValueError):
    """A saved record has a form the desk listing cannot read."""


def read_desk_record(path: Path, shape: type, default=None):
    """Read an optional JSON object or list of objects without silently dropping an unfamiliar record."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (IsADirectoryError, ValueError) as e:
        raise DeskRecordError(path) from e
    if not isinstance(record, shape) or (shape is list and any(not isinstance(item, dict) for item in record)):
        raise DeskRecordError(path)
    return record


class BrokenTaskRecord(SystemExit):
    """A task's record is there but is no JSON object. Commands end with this; a server round goes on (serve_step)."""


class TaskList(list):
    """The task records read, and `broken`: the ids of those there but no JSON object, whose runs may still go on."""
    broken = ()


def read_task_object(path: Path):
    """A task's record; None when it is gone, DeskRecordError when it is no JSON object. What keeps the file from
    being read at all (OSError, or bytes that are not UTF-8) comes as it is."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        record = None
    if not isinstance(record, dict):
        raise DeskRecordError(path)
    return record


def read_related(path: Path) -> dict:
    """The record of a task another one names, for what is only said of it: {} when it is gone or broken."""
    m = read_json(path)
    return m if isinstance(m, dict) else {}


def read_task_record(path: Path):
    """Read a task in a merge hold's chain, distinguishing missing from damaged records."""
    m = read_desk_record(path, dict)
    if m is not None and (m.get("id") != path.parent.name or not isinstance(m.get("state"), str)
                          or any(not isinstance(m.get(field) or "", str)
                                 for field in ("parent", "replaced_by", "restored_parent"))):
        raise DeskRecordError(path)
    return m


def _is_int(v, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _number_field_problems(at: str, values: dict, specs: dict[str, FieldSpec], *names: str) -> list[str]:
    problems = []
    for name in names or specs:
        spec = specs[name]
        if spec.limits is None or (name not in values and (spec.default is None or not spec.save_default)):
            continue
        lo, hi = spec.limits
        if not _is_int(values.get(name, spec.default), lo, hi):
            problems.append(f"{at}: {name} must be from {lo} to {hi}")
    return problems


def _finite_number(v) -> bool:
    """A number that can be used in floating-point price calculations."""
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def mailbox_settings(s: dict) -> str:
    """Read the old spelling, returning its effective key for validation; save only the new spelling."""
    key = ("release_test_mailboxes" if "release_test_mailboxes" in s and "release_mailboxes" not in s
           else "release_mailboxes")
    if "release_test_mailboxes" in s:
        s.setdefault("release_mailboxes", s.pop("release_test_mailboxes"))
    return key


class SettingsProblem(str):
    """Keep the terminal sentence, with a code and values for the page to word itself."""
    def __new__(cls, text, code, **values):
        problem = super().__new__(cls, text)
        problem.detail = {"code": code, "values": values}
        return problem


def mailbox_allow_problem(entry) -> str:
    """Why an allowlist entry is not a full address or @domain; empty when it is valid."""
    if not isinstance(entry, str):
        return SettingsProblem("must be a full address or @domain", "address")
    if not entry:
        return SettingsProblem("an empty entry is not allowed", "empty")
    if len(entry) > 254:
        return SettingsProblem("must be at most 254 characters", "length")
    if any(c.isspace() for c in entry):
        return SettingsProblem("spaces or other whitespace are not allowed", "whitespace")
    if any(c in entry for c in "*?[]"):
        return SettingsProblem("pattern characters (*?[]) are not allowed", "pattern")
    if entry == "@":
        return SettingsProblem("@ alone needs a domain", "domain")
    if entry.count("@") != 1:
        return SettingsProblem("must contain exactly one @, in a full address or @domain", "at")
    if any(not label for label in entry.split("@", 1)[1].split(".")):
        return SettingsProblem("the domain must not contain an empty label", "empty_label")
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    domain = rf"{label}(?:\.{label})*"
    if not re.fullmatch(rf"(?:[A-Za-z0-9._%+-]+)?@{domain}", entry):
        return SettingsProblem("must be a full address or @domain", "address")
    domain = entry.rsplit("@", 1)[1]
    if "." not in domain:
        return SettingsProblem("the domain must contain a dot", "dot")
    if not re.fullmatch(r"[A-Za-z]{2,}", domain.rsplit(".", 1)[-1]):
        return SettingsProblem("the domain's last label must be at least two letters", "last_label")
    return ""


def forbidden_pattern(entry: str) -> tuple:
    """A safe compiled pattern and no problem, or no pattern and why the page must refuse it.

    Scans use refused patterns as literals so settings saved before patterns existed keep working.
    """
    if len(entry) > 200:
        return None, SettingsProblem("a pattern must be at most 200 characters, including re:", "length")
    try:
        from re import _parser as parser
    except ImportError:  # Python before 3.11
        import sre_parse as parser

    def walk(nodes):
        kinds = set()
        for op, arg in nodes:
            name = str(op)
            kinds.add(name)
            if name == "SUBPATTERN":
                kinds.update(walk(arg[-1]))
            elif name == "BRANCH":
                for branch in arg[1]:
                    kinds.update(walk(branch))
            elif name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
                body = walk(arg[2])
                if arg[1] >= 2 and body & {"SUBPATTERN", "BRANCH", "MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
                    raise ValueError(SettingsProblem("a repeat of two or more must not contain a group, alternation or another "
                                                     "repeat: it can backtrack badly", "repeat"))
                kinds.update(body)
            elif name in ("ASSERT", "ASSERT_NOT"):
                kinds.update(walk(arg[1]))
            elif name == "ATOMIC_GROUP":
                kinds.update(walk(arg))
            elif name == "GROUPREF_EXISTS":
                kinds.update(walk(arg[1]))
                kinds.update(walk(arg[2] or []))
            elif name == "GROUPREF":
                raise ValueError(SettingsProblem("backreferences are not allowed: they can backtrack badly", "reference"))
        return kinds

    try:
        parsed = parser.parse(entry[3:], re.IGNORECASE)
        try:
            walk(parsed)
        except ValueError as e:
            return None, e.args[0]
        pattern = re.compile(entry[3:], re.IGNORECASE)
        if pattern.search("") is not None:
            return None, SettingsProblem("the pattern matches the empty string", "empty")
    except Exception as e:
        # Python versions differ in the errors raised for invalid SRE code.
        return None, SettingsProblem(f"the pattern does not compile: {e}", "compile", error=str(e))
    return pattern, ""


def forbidden_exceptions_ok(exceptions) -> bool:
    """Malformed settings disable all lane exceptions; the page names the key for repair. as, which the page's save
    records: {lane: {repo, base}}, what each lane was then."""
    return isinstance(exceptions, list) and all(
        isinstance(x, dict) and set(x) in ({"entry", "lanes"}, {"entry", "lanes", "as"})
        and isinstance(x["entry"], str) and x["entry"].strip() and not _has_control(x["entry"])
        and isinstance(x["lanes"], list) and all(isinstance(lane, str) and NAME.fullmatch(lane)
                                                for lane in x["lanes"])
        and (isinstance(x.get("as", {}), dict) and all(
            isinstance(lane, str) and NAME.fullmatch(lane) and isinstance(v, dict) and set(v) == {"repo", "base"}
            and all(isinstance(v[k], str) and not _has_control(v[k]) for k in v)
            for lane, v in x.get("as", {}).items())) for x in exceptions)


def exception_as(ln) -> dict:
    """What a forbidden-word exception records of a lane when the page saves it: its repository and base branch
    (both empty when there is no such lane)."""
    if not isinstance(ln, dict) or not isinstance(ln.get("repo"), str):
        return {"repo": "", "base": ""}
    return {"repo": str(Path(ln["repo"]).expanduser().resolve()), "base": str(ln.get("base") or "main")}


def exception_lapsed(s: dict, x: dict, lane: str, zh: bool = False) -> str:
    """'' while the exception x counts on the lane: the lane is on the desk with the repository and base branch the
    page's save recorded; otherwise why not (zh: in Chinese, for the page). An exception saved before hansa
    recorded them counts on no lane until it is saved again."""
    ln = (s.get("lanes") or {}).get(lane) if isinstance(s.get("lanes"), dict) else None
    if not isinstance(ln, dict):
        return f"工作线 {lane} 不在工作台上" if zh else f"lane {lane} is not on the desk"
    again = "；请在网页上重新保存这条豁免" if zh else "; save the exception again on the page"
    then = x.get("as", {}).get(lane) if isinstance(x.get("as"), dict) else None
    if not isinstance(then, dict):
        return ("保存这条豁免时 Hansa 还没记下工作线的仓库和基础分支" + again if zh else
                "the exception was saved before hansa recorded the lane's repository and base branch" + again)
    if not then.get("repo"):
        return (f"保存这条豁免时工作线 {lane} 还不在工作台上" + again if zh else
                f"lane {lane} was not on the desk when the exception was saved" + again)
    now_as = exception_as(ln)
    if then.get("repo") != now_as["repo"]:
        return (f"保存这条豁免之后工作线 {lane} 的仓库变了：现在是 {now_as['repo']}" + again if zh else
                f"lane {lane}'s repository changed since the exception was saved: now {now_as['repo']}" + again)
    if then.get("base") != now_as["base"]:
        return (f"保存这条豁免之后工作线 {lane} 的基础分支变了：现在是 {now_as['base']}" + again if zh else
                f"lane {lane}'s base branch changed since the exception was saved: now {now_as['base']}" + again)
    return ""


def record_exceptions(given, lanes: dict, before) -> object:
    """The page's save of the forbidden-word exceptions: each lane a row names is recorded with the repository and
    base branch it has now, unless the row was saved with that lane before (before: the list as it was), when what
    was recorded then is kept, an exception saved before hansa recorded them as much (it stays unrecorded): the
    page has a lane recorded anew by sending null for it in the row's as (its button to save it again does). What
    else the page sends in as is never taken."""
    if not isinstance(given, list):
        return given
    before = before if isinstance(before, list) else []
    out = []
    for x in given:
        if not (isinstance(x, dict) and isinstance(x.get("entry"), str) and isinstance(x.get("lanes"), list)
                and all(isinstance(lane, str) for lane in x["lanes"]) and isinstance(x.get("as", {}), dict)):
            out.append(x)  # refused by validate
            continue
        sent = x.get("as", {})
        recorded = {}
        for lane in x["lanes"]:
            was = [y for y in before if isinstance(y, dict) and y.get("entry") == x["entry"]
                   and isinstance(y.get("lanes"), list) and lane in y["lanes"]]
            if was and not (lane in sent and sent[lane] is None):
                then = next((y["as"][lane] for y in was if isinstance(y.get("as"), dict)
                             and isinstance(y["as"].get(lane), dict)), None)
                if then is not None:
                    recorded[lane] = then
            else:
                recorded[lane] = exception_as(lanes.get(lane) if isinstance(lanes, dict) else None)
        out.append({"entry": x["entry"], "lanes": x["lanes"], **({"as": recorded} if recorded else {})})
    return out


def current_settings(settings: dict) -> dict:
    """Normalize defaults and ignore retired settings from older desks without changing the file."""
    s = copy.deepcopy(settings)
    for key in ("design", "browser", "coordinator_read", "audits_cost", "alert_bark"):
        s.pop(key, None)
    co = s.get("coordinator")
    if isinstance(co, dict):
        co.pop("audits_cost", None)
    cc = s.get("coordinator_compact")
    if isinstance(cc, dict):
        for key in ("long_idle_at", "long_idle_min"):
            cc.pop(key, None)
    for p in (s.get("providers", {}).values() if isinstance(s.get("providers"), dict) else ()):
        if isinstance(p, dict):
            p.pop("rest_minutes", None)
            if kind := adapter_kind(p):
                for field, default in kind["fields"].items():
                    if default is not None:
                        p.setdefault(field, copy.deepcopy(default))
    for lane in (s.get("lanes", {}).values() if isinstance(s.get("lanes"), dict) else ()):
        if isinstance(lane, dict):
            for key in ("preview", "preview_wait_s", "note"):
                lane.pop(key, None)
    return s


def work_lane_problem(s: dict, name, *, verifying: bool = False) -> str:
    """Why this lane cannot take the queued work; also used by dispatch and its waiting reasons."""
    ln = s["lanes"].get(name, {})
    if ln.get("merge_lane"):
        return f"lane {name} is a merge lane and takes no work"
    if ln.get("verify_for") and not verifying:
        return f"lane {name} is a verify lane and takes only verifications"
    return ""


def desk_name_problem(name) -> str:
    """The same character limits for page saves and names read for public headings."""
    if (not isinstance(name, str) or len(name) > 40 or _has_control(name)
            or any(unicodedata.category(c) == "Cf" for c in name)):
        return SettingsProblem("desk_name must be at most 40 characters on one line, without control or format characters",
                               "desk_name", max=40)
    return ""


def validate(s: dict, root=None, page: bool = False, before: dict | None = None, mailbox_key: str = "") -> list:
    """Every problem with a settings object, in words; empty means valid. root: the desk's folder,
    which no lane's write list may reach into. page: the page's save, which cannot change lanes, so the refused
    rules a lane's allowed commands hold are not its problems (allow_problems shows them there as warnings).
    before: saved settings, to name the existing merge lane when refusing a second one.
    mailbox_key: the spelling before normalization, for a bad boolean's error."""
    def rule(text, field, reason, **values):
        return SettingsProblem(text, "field_rule", field=field, reason=reason, **values)

    p = []
    if not isinstance(s, dict):
        return ["settings must be an object"]
    s = current_settings(s)
    original_key = mailbox_settings(s)
    mailbox_key = mailbox_key or original_key
    p += [f"unknown setting: {k}" for k in s if k not in SETTING_SPECS]
    name_problem = desk_name_problem(s.get("desk_name", ""))
    if name_problem:
        p.append(name_problem)
    bench_default = SETTING_SPECS["bench"].default
    bench = s.get("bench", bench_default)
    if (not isinstance(bench, dict) or set(bench) != set(bench_default)
            or type(bench["enabled"]) is not bool or type(bench["generation"]) is not int
            or bench["generation"] < 0 or bench["build"] not in ("absent", "building", "ready", "failed")
            or not all(isinstance(bench[k], str) for k in ("recipe", "failure"))
            or (bench["acceptance"] is not None and (not isinstance(bench["acceptance"], dict)
                or type(bench["acceptance"].get("generation")) is not int
                or bench["acceptance"]["generation"] < 1
                or bench["acceptance"].get("status") not in ("passed", "failed", "incomplete")))):
        p.append("bench must contain enabled, generation, build, recipe, acceptance and failure records")
    by = s.get(HIDDEN_BY, {})
    if not isinstance(by, dict) or not all(isinstance(v, dict) and isinstance(v.get("by"), str)
                                           and isinstance(v.get("at"), (int, float)) for v in by.values()):
        p.append(f"{HIDDEN_BY} must map each entry the coordinator added to what workers may not read to who added "
                 "it and when")
    kept = s.get("workers_may_not_read", [])
    if not isinstance(kept, list) or len(kept) > MAX_DENY or not all(isinstance(x, str) for x in kept):
        p.append(rule(DENY_LIST_WHY, "workers_may_not_read", "paths", max=MAX_DENY))
        kept = []
    kept = deny_split(kept, root)[0]  # whatever the lanes: a lane's repository gives way to the list, below
    listed = s.get("releases_without_asking", [])
    if not isinstance(listed, list) or len(listed) > 100 or not all(_listed_ok(x) for x in listed):
        p.append(rule("the releases without asking must be a list of lanes and their release targets, each a lane name "
                      "and a target name (lowercase letters, digits and '-'; none for the lane's unnamed target)",
                      "releases_without_asking", "targets"))
    words = s.get("release_forbidden", [])
    if s.get("release_direct", "record") not in ("record", "hold"):
        p.append(rule("release_direct must be record or hold", "release_direct", "direct"))
    if not isinstance(s.get("release_mailboxes", False), bool):
        p.append(rule(f"{mailbox_key} must be true or false", "release_mailboxes", "boolean"))
    if not isinstance(s.get("settings_from_outside", False), bool):
        p.append(rule("settings_from_outside must be true or false", "settings_from_outside", "boolean"))
    mailbox_allow = s.get("release_mailbox_allow", [])
    if not isinstance(mailbox_allow, list) or len(mailbox_allow) > MAX_MAILBOX_ALLOW:
        p.append(SettingsProblem(f"release_mailbox_allow must be a list of at most {MAX_MAILBOX_ALLOW} entries, one per line",
                                 "mailbox_list", max=MAX_MAILBOX_ALLOW))
    else:
        seen = {}
        for i, entry in enumerate(mailbox_allow, 1):
            why = mailbox_allow_problem(entry)
            if why:
                p.append(SettingsProblem(f"release_mailbox_allow entry {i}: {why}", "mailbox_entry",
                                         entry=i, reason=why.detail["code"], max=254))
            else:
                folded = entry.casefold()
                if folded in seen:
                    p.append(SettingsProblem(f"release_mailbox_allow entry {i} repeats entry {seen[folded]}",
                                             "mailbox_duplicate", entry=i, previous=seen[folded]))
                else:
                    seen[folded] = i
    if not isinstance(words, list) or len(words) > MAX_WORDS or not all(
            isinstance(x, str) and x.strip() and len(x) <= 200 and not _has_control(x) for x in words):
        p.append(rule(f"the words no release may send out must be a list of up to {MAX_WORDS} words or phrases, one per "
                      "line, each up to 200 characters", "release_forbidden", "words", max=MAX_WORDS, length=200))
    if isinstance(words, list):
        for i, entry in enumerate(words, 1):
            if not isinstance(entry, str) or not entry.startswith("re:"):
                continue
            _, why = forbidden_pattern(entry)
            if why:
                detail = getattr(why, "detail", {})
                p.append(SettingsProblem(f"release_forbidden entry {i}: {why}", "forbidden_pattern",
                                         entry=i, reason=detail.get("code", "unknown"), max=200,
                                         **detail.get("values", {})))
    exceptions = s.get("release_forbidden_except", [])
    if not forbidden_exceptions_ok(exceptions):
        empty = [x for x in (exceptions if isinstance(exceptions, list) else [])
                 if isinstance(x, dict) and isinstance(x.get("entry"), str) and not x["entry"].strip()
                 and isinstance(x.get("lanes"), list) and all(isinstance(lane, str) for lane in x["lanes"])]
        if empty:
            p.extend(rule(f"release_forbidden_except: the exception for lanes {', '.join(x['lanes'])} has no entry",
                          "release_forbidden_except", "exception_empty", lanes=x["lanes"])
                     for x in empty)
        else:
            p.append(rule("release_forbidden_except must be a list of entries as written in release_forbidden and their "
                          "lanes (a list of lane names), with the repository and base branch the page recorded of "
                          "each lane", "release_forbidden_except", "exceptions"))
    elif isinstance(words, list):
        # lane_words compares the original spellings, before the scan compiles re: patterns.
        # Keep spaces and the prefix intact; neither a regex match nor casefolding identifies an entry.
        p.extend(rule(f"release_forbidden_except: exception {i} "
                      f"({('lanes ' + ', '.join(x['lanes'])) if x['lanes'] else 'no lanes'}) "
                      "names no entry in release_forbidden", "release_forbidden_except", "exception_missing",
                      entry=i, lanes=x["lanes"])
                 for i, x in enumerate(exceptions, 1) if x["entry"] not in words)
    al = s.get("alert", {"command": ""})
    from .alert_push import problems as push_problems
    p.extend(push_problems(s.get("alert_push", [])))
    if s.get("alert_language", "en") not in ("en", "zh"):
        p.append(rule('alert_language must be "en" or "zh"', "alert_language", "language"))
    if (not isinstance(al, dict) or set(al) - {"command", "by", "at", "outside"} or not isinstance(al.get("command", ""), str)
            or len(al.get("command", "")) > 1000 or _has_control(al.get("command", ""))):
        p.append(rule("the alert command must be one shell command line (up to 1000 characters)",
                      "alert", "command", max=1000))
    elif "outside" in al and not (isinstance(al["outside"], list) and all(
            isinstance(x, dict) and isinstance(x.get("path"), str) and set(x) <= {"path", "sha256", "why", "why_zh"}
            and all(isinstance(v, str) for v in x.values()) for x in al["outside"])):
        p.append("alert.outside is hansa's record of the files the alert command names outside the desk's secrets/: "
                 "a list of their paths and fingerprints; save the alert command again on the page")
    cc = s.get("coordinator_compact", {})
    if not isinstance(cc, dict) or set(cc) - set(COMPACT_DEFAULTS) or not all(
            _is_int(v, *COMPACT_MOST[k]) for k, v in cc.items()):
        p.append(SettingsProblem("coordinator_compact: compact when idle at and compact while working at must be whole numbers of "
                                 "tokens from 100,000 to 1,000,000", "compact", min=100000, max=1000000))
    ca = s.get("coordinator_alert", {})
    if not isinstance(ca, dict) or set(ca) - set(COORDINATOR_ALERT):
        p.append(rule("coordinator_alert must hold " + ", ".join(COORDINATOR_ALERT) + ", each a whole number of minutes",
                      "coordinator_alert", "minutes"))
    else:
        p += [SettingsProblem(f"coordinator_alert: {COORDINATOR_ALERT_WHAT[k]} ({k}) must be a whole number from 0 (off) to "
                              f"{COORDINATOR_ALERT_MOST}, not {json.dumps(v)}", "whole_number",
                              field=k, min=0, max=COORDINATOR_ALERT_MOST) for k, v in ca.items()
              if not _is_int(v, 0, COORDINATOR_ALERT_MOST)]
    lo, hi = SETTING_SPECS["concurrency"].limits
    if not _is_int(s.get("concurrency"), lo, hi):
        p.append(SettingsProblem(f"concurrency must be a whole number from {lo} to {hi}", "whole_number",
                                 field="concurrency", min=lo, max=hi))
    for key in ("disk_floor", "memory_floor"):
        spec = SETTING_SPECS[key]
        lo, hi = spec.limits
        fl = s.get(key, spec.default)
        if not isinstance(fl, (int, float)) or isinstance(fl, bool) or not lo <= fl <= hi or fl != fl:
            p.append(SettingsProblem(f"{key} must be a number of GB from {lo} (off) to {hi}", "gb_number",
                                     field=key, min=lo, max=hi))
    lo, hi = SETTING_SPECS["cool_minutes"].limits
    if not _is_int(s.get("cool_minutes"), lo, hi):
        p.append(SettingsProblem(f"cool_minutes must be a whole number from {lo} to {hi}", "whole_number",
                                 field="cool_minutes", min=lo, max=hi))

    provs = s.get("providers")
    if not isinstance(provs, dict) or not provs:
        p.append(rule("at least one provider is needed", "providers", "provider_required"))
        provs = {}
    for name, pv in provs.items():
        at = f"provider {name}"
        if not NAME.match(name):
            p.append(rule(f"{at}: use lowercase letters, digits and '-'", "provider_name", "name", provider=name))
        if not isinstance(pv, dict):
            p.append(rule(f"{at}: must be an object", "providers", "object", provider=name))
            continue
        if {"key", "api_key", "token"} & set(pv):
            p.append(rule(f"{at}: keys are not kept in settings; use the key box on the page", "providers", "key", provider=name))
        if "connection" in pv:
            p += connection_problems(name, pv, provs, before)
            continue
        kind = adapter_kind(pv)
        fields = set(kind["fields"]) if kind else {"config_dir", "base_url"}
        extra = set(pv) - {"kind", "model", "effort", "note", "key", "api_key", "token"} - fields
        if extra:
            p.append(rule(f"{at}: unknown field(s): {', '.join(sorted(extra))}", "providers", "unknown_fields",
                          provider=name, fields=sorted(extra)))
        if pv.get("kind") not in provider_kinds():
            p.append(rule(f"{at}: kind must be " + ", ".join(repr(k) for k in provider_kinds()),
                          "kind", "kind", provider=name))
        if not isinstance(pv.get("model"), str) or not pv.get("model", "").strip():
            p.append(rule(f"{at}: model is required", "model", "required", provider=name))
        if pv.get("effort", "") not in EFFORTS:
            p.append(rule(f"{at}: effort must be one of {', '.join(e or '(blank)' for e in EFFORTS)}", "effort", "effort",
                          provider=name, choices=[e for e in EFFORTS if e]))
        if kind:
            p += kind["problems"](name, pv, s, root)
            continue
        url = pv.get("base_url", "")
        if pv.get("kind") == "compatible" and url and not str(url).startswith(("https://", "http://")):
            p.append(rule(f"{at}: the endpoint address must start with https://", "base_url", "https", provider=name))
        cdir = pv.get("config_dir", "")
        if cdir and not str(cdir).startswith("/"):  # nothing expands ~ for a worker
            p.append(rule(f"{at}: config_dir must be a full path starting with /", "config_dir", "path", provider=name))

    lanes = s.get("lanes")
    if not isinstance(lanes, dict):
        p.append("lanes must be an object")
        lanes = {}
    merge_lanes = {}
    for name, ln in lanes.items():
        at = f"lane {name}"
        if not NAME.match(name):
            p.append(f"{at}: use lowercase letters, digits and '-'")
        if not isinstance(ln, dict):
            p.append(f"{at}: must be an object")
            continue
        extra = set(ln) - LANE_FIELD_SPECS.keys()
        if extra:
            p.append(f"{at}: unknown field(s): {', '.join(sorted(extra))}")
        if not isinstance(ln.get("repo"), str) or not ln.get("repo", "").startswith("/"):
            p.append(f"{at}: repo must be an absolute path")
        if not isinstance(ln.get("merge_lane", False), bool):
            p.append(f"{at}: merge_lane must be true or false")
        elif ln.get("merge_lane") and isinstance(ln.get("repo"), str):
            target = (resolved(ln["repo"]) or ln["repo"], ln.get("base") or "main")
            if target in merge_lanes:
                refused, other = name, merge_lanes[target]
                was = ((before or {}).get("lanes") or {}).get(name) or {}
                if (was.get("merge_lane") and isinstance(was.get("repo"), str)
                        and (resolved(was["repo"]) or was["repo"], was.get("base") or "main") == target):
                    refused, other = other, name
                p.append(f"lane {refused}: lane {other} is already the merge lane for this repository and "
                         f"base {target[1]}; at most one merge lane serves each repository and base")
            else:
                merge_lanes[target] = name
        was = ((before or {}).get("lanes") or {}).get(name) or {}
        if ln.get("merge_lane") and lane_targets(ln) and (not was.get("merge_lane") or any(
                t != lane_targets(was).get(n) for n, t in lane_targets(ln).items())):
            p.append(merge_targets_problem(name, ln))  # old targets may be removed one at a time
        verify_for = ln.get("verify_for", [])
        if not isinstance(verify_for, list) or not all(isinstance(n, str) for n in verify_for):
            p.append(f"{at}: verify_for must be a list of lane names")
        elif verify_for:
            if ln.get("merge_lane"):
                p.append(f"{at}: a merge lane cannot be a verify lane")
            for n in verify_for:
                other = lanes.get(n)
                if n == name:
                    p.append(f"{at}: verify_for cannot name itself")
                elif not isinstance(other, dict):
                    p.append(f"{at}: verify_for names no lane {n}")
                elif other.get("merge_lane"):
                    p.append(f"{at}: verify_for cannot name lane {n}: it is a merge lane")
                elif other.get("verify_for"):
                    p.append(f"{at}: verify_for cannot name lane {n}: it is a verify lane")
                elif (isinstance(ln.get("repo"), str) and isinstance(other.get("repo"), str)
                      and (resolved(ln["repo"]) or ln["repo"]) != (resolved(other["repo"]) or other["repo"])):
                    p.append(f"{at}: verify_for cannot name lane {n}: it is on another repository")
        order = ln.get("providers")
        if not isinstance(order, list) or not order:
            p.append(f"{at}: list at least one provider")
        else:
            p += [SettingsProblem(f"{at}: unknown provider {x}", "lane_provider", lane=name, provider=x)
                  for x in order if x not in provs]
        allow = ln.get("allow", [])
        if not isinstance(allow, list):
            p.append(f"{at}: allow must be a list of rules such as Bash(pnpm test:*)")
        elif not page:  # one saved before it was refused is left out of runs; the page shows it as a warning
            p += allow_problems(name, ln)
        hosts = ln.get("network", [])
        if not isinstance(hosts, list) or len(hosts) > MAX_HOSTS or not all(is_host(h) for h in hosts):
            p.append(f"{at}: network must be a list of up to {MAX_HOSTS} host names such as registry.npmjs.org, "
                     "*.pypi.org or localhost:3000")
        if isinstance(ln.get("repo"), str) and ln["repo"].startswith("/"):
            # the coordinator sets a lane's repository: none goes where the principal keeps workers from reading
            p += [f"{at}: repo cannot be {ln['repo']}: it is {d} or inside it, which the principal keeps workers "
                  "from reading (the web page, Settings)" for d in kept if _above(d, ln["repo"])][:1]
        env = ln.get("env", {})
        p += [f"{at}: {x}" for x in write_problems(ln.get("write", []), ln.get("repo"), root, connected_providers(s), kept, env,
                                                   other_envs(lanes, ln), lanes=lanes)]
        if not isinstance(env, dict):
            p.append(f"{at}: env must be an object")
        else:
            p += [f"{at}: env {k} {why}" for k, why in env_problems(env, root)]
        for field in ("check", "merge_check", "setup", "release"):
            if not isinstance(ln.get(field, ""), str) or len(ln.get(field, "")) > 1000:
                p.append(f"{at}: {field} must be one shell command line (up to 1000 characters)")
        p += [f"{at}: {f} {message_problem(ln[f])}" for f in MESSAGE_FIELDS if message_problem(ln.get(f, ""))]
        if identity_problem(ln.get("identity", "")):
            p.append(f"{at}: identity {identity_problem(ln['identity'])}")
        p += [f"{at}: {x}" for x in target_problems(ln, name)]
        files = ln.get("release_files", [])
        if not isinstance(files, list) or len(files) > MAX_RELEASE_FILES or not all(
                isinstance(x, str) and release_file_ok(x) for x in files):
            p.append(f"{at}: release_files must be a list of up to {MAX_RELEASE_FILES} paths or globs relative to the "
                     "repository, such as pom.xml, **/pom.xml or tools/release.sh (no leading /, no .., no spaces)")
        p += _number_field_problems(at, ln, LANE_FIELD_SPECS)

    co = s.get("coordinator")
    if not isinstance(co, dict):
        p.append(rule("coordinator must be an object", "coordinator", "object"))
    else:
        if co.get("provider") not in provs:
            p.append(rule("coordinator: unknown provider", "provider", "provider", scope="coordinator"))
        elif adapter_kind(provider_entry(s, co["provider"])):
            p.append(rule(f"coordinator: provider {co['provider']} is {provider_entry(s, co['provider'])['kind']}; "
                          "the coordinator's session is Claude Code",
                          "provider", "kind", scope="coordinator", provider=co["provider"]))
        if co.get("effort", "") not in EFFORTS:
            p.append(rule("coordinator: effort is not a known level", "effort", "effort", scope="coordinator",
                          choices=[e for e in EFFORTS if e]))
        # null (a hand edit) counts as not set, as the empty string does: the start falls back to the provider's model
        if co.get("model") not in ("", None) and not model_name_ok(co["model"]):
            # no other field's name in the words: the page shows a coordinator: problem at each field it names
            p.append(rule("coordinator: model must be empty or a model name (letters, digits and ._:-/[], not "
                          "starting with -)", "model", "model_name", scope="coordinator"))

    hm = s.get("helpers_model")
    if hm not in ("", None) and not model_name_ok(hm):  # null counts as not set, as for the coordinator's model
        p.append(rule("helpers_model: the helpers' model must be empty (the coordinator's model) or a model name "
                      "(letters, digits and ._:-/[], not starting with -)", "helpers_model", "model_name"))
    he = s.get("helpers_effort", "")
    if not isinstance(he, str) or he not in EFFORTS:
        p.append(rule(f"helpers_effort: the helpers' effort must be one of {', '.join(EFFORTS[1:])}, "
                      "or empty for each helper's own effort", "helpers_effort", "effort", choices=list(EFFORTS[1:])))

    prices = s.get("prices")
    if not isinstance(prices, dict):
        p.append(rule("prices must be an object", "prices", "object"))
    else:
        for model, pr in prices.items():
            p.extend(price_problems(model, pr))
    return p


def price_problems(model: str, pr):
    """Yield every settings problem. The account reader can stop at the first bad field."""
    if not isinstance(pr, dict) or "in" not in pr or "out" not in pr:
        yield SettingsProblem(f"price {model}: needs at least in and out", "price_required", model=model)
        return
    for k, v in pr.items():
        if k not in PRICE_FIELDS:
            yield f"price {model}: unknown field {k}"
        elif not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0 or not _finite_number(v):
            yield SettingsProblem(f"price {model}: {k} must be a finite number, 0 or more; use a smaller price if too large",
                                  "price_number", model=model, field=k, min=0)


def connection_problems(name: str, pv: dict, provs: dict, before: dict | None = None) -> list:
    """An entry with `connection`: it names another entry that has no `connection` of its own (one level only), and
    holds nothing else of a connection. before: the saved settings, to say an entry it names cannot be removed."""
    def rule(text, reason, **values):
        return SettingsProblem(text, "field_rule", field="connection", reason=reason, provider=name, **values)

    at, c, p = f"provider {name}", pv.get("connection"), []
    if not isinstance(c, str) or not NAME.match(c):
        p.append(rule(f"{at}: connection must be the name of another provider entry", "connection_name"))
    elif c == name:
        p.append(rule(f"{at}: connection names {name} itself; name another entry whose connection it uses",
                      "connection_self"))
    elif c not in provs:
        saved = before.get("providers") if isinstance(before, dict) else None
        if isinstance(saved, dict) and c in saved:
            users = connection_users({"providers": provs}, c)
            p.append(rule(f"provider {c} cannot be removed while {', '.join(users)} use its connection; "
                          f"remove {'them' if len(users) > 1 else 'it'} first or give it its own connection",
                          "connection_removed", connection=c, users=users))
        else:
            p.append(rule(f"{at}: connection names {c}, which is not a provider entry", "connection_missing",
                          connection=c))
    elif not isinstance(provs[c], dict):
        pass  # that entry's own problem says it
    elif "connection" in provs[c]:
        p.append(rule(f"{at}: connection names {c}, which uses {provs[c].get('connection')}'s connection itself; "
                      f"name an entry with a connection of its own (one level only)", "connection_chain", connection=c))
    held = [f for f in connection_fields() if f in pv]
    if held:
        p.append(rule(f"{at}: {', '.join(held)} belong to the connection, which it takes from "
                      f"{c if isinstance(c, str) else 'the entry it names'}; an entry with connection holds only "
                      "model, effort and note", "connection_fields", fields=held))
    extra = sorted(set(pv) - set(CONNECTION_OWN) - set(connection_fields()) - {"key", "api_key", "token"})
    if extra:
        p.append(SettingsProblem(f"{at}: unknown field(s): {', '.join(extra)}", "field_rule", field="providers",
                                 reason="unknown_fields", provider=name, fields=extra))
    if not isinstance(pv.get("model"), str) or not pv.get("model", "").strip():
        p.append(SettingsProblem(f"{at}: model is required", "field_rule", field="model", reason="required", provider=name))
    if pv.get("effort", "") not in EFFORTS:
        p.append(SettingsProblem(f"{at}: effort must be one of {', '.join(e or '(blank)' for e in EFFORTS)}", "field_rule",
                                 field="effort", reason="effort", provider=name, choices=[e for e in EFFORTS if e]))
    return p


def env_paths(value, home: str) -> list:
    """The full paths a lane's env value names: its parts between `:`, spaces, `=` and `,` that start with /
    (or with ~/, the account's home folder)."""
    parts = re.split(r"[:=,\s]+", value) if isinstance(value, str) else []
    parts = [home + x[1:] if x == "~" or x.startswith("~/") else x for x in parts]
    return [_plain(x) for x in dict.fromkeys(parts) if x.startswith("/") and "\0" not in x]


def env_problems(env: dict, root=None) -> list:
    """What is wrong with a lane's env: (the name, why), one for each variable that cannot be set."""
    p, home = [], None
    for k, v in env.items():
        if not isinstance(k, str) or not ENV_NAME.match(k) or not isinstance(v, str):
            p.append((k, "must be NAME=text"))
        elif k in MANAGED_ENV or k.startswith(("ANTHROPIC_", *(e["env_prefix"] for e in ADAPTER_KINDS.values()))):
            p.append((k, "is set from the provider, not the lane"))
        elif k.startswith(RUN_ENV_PREFIXES) or k in RUN_ENV_NAMES:
            p.append((k, RUN_ENV_WHY))
        elif k in SHELL_ENV_NAMES:
            p.append((k, SHELL_ENV_WHY))
        else:
            home = home or account_home()
            odd = [d for d in v.split(os.pathsep) if not d.startswith("/")] if k == "PATH" else []
            inside = [d for d in env_paths(v, home) if root and _above(str(root), d)]
            if odd:  # it would be looked for in the worktree, which workers write
                p.append((k, f"cannot have the entry {odd[0]!r}: each folder on a lane's PATH must be a full path "
                             "starting with /, and none may be empty (such an entry is looked for in the "
                             "worktree, which workers write)"))
            elif inside:
                p.append((k, f"cannot name {inside[0]}: it is the desk or inside it (workers write the "
                             "worktrees; name a place in the worktree inside the check or setup command instead)"))
    return p


def other_envs(lanes, lane) -> dict:
    """The env of each other lane on the desk, by the lane's name: what any of them names is closed to this
    lane's workers too (write_problems)."""
    return {n: ln["env"] for n, ln in (lanes.items() if isinstance(lanes, dict) else ())
            if ln is not lane and isinstance(ln, dict) and isinstance(ln.get("env"), dict)}


def lane_env(env, root=None) -> tuple:
    """A lane's env as a run may be given it: (the variables that pass the checks now, a line for each left
    out). The env is checked on saving, but one saved before a check was there would still reach the lane's
    commands."""
    if not isinstance(env, dict):
        return {}, ([] if env is None else ["left out of this run: the whole env: it must be an object of "
                                            "NAME=text (the env is changed with hansa lane set)"])
    bad = dict(env_problems(env, root))
    return ({k: v for k, v in env.items() if k not in bad},
            [f"left out of this run: {k} {why} (the env is changed with hansa lane set)" for k, why in bad.items()])


def key_problem(k: str) -> str:
    """What makes this not look like a bare key; '' when it looks fine."""
    if re.search(r"\s", k):
        return "the key has spaces or line breaks in it; paste only the key"
    if k[:1] in "\"'“‘" or k[-1:] in "\"'”’":
        return "the key is wrapped in quotes; paste it without them"
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", k):
        return "this looks like NAME=key; paste only the part after ="
    if re.search(r"[*•…]|\.\.\.", k):
        return "this looks like a masked key (with * or ...); copy the full key"
    if k.lower().startswith("bearer"):
        return "leave out the word Bearer; paste only the key"
    if len(k) < 8:  # hansa looks for keys in what agents write; one this short would match ordinary text
        return "this is too short to be a key; paste the whole key"
    return ""


def is_host(h) -> bool:
    """A host name for a lane's network list, optionally *. in front and :port behind."""
    m = HOST.match(h) if isinstance(h, str) and len(h) <= 260 else None
    return bool(m) and (m["port"] is None or 0 < int(m["port"]) < 65536)


def _folds(folder: str, st) -> bool:
    """Whether the volume an existing folder is on ignores case: a name there spelled in the other case is
    the same file."""
    dev = st.st_dev
    if dev not in _FOLDS:
        found, at = None, folder
        while found is None:
            up, name = os.path.split(at)
            if up == at:  # the top, however it is spelled
                break
            try:
                if os.stat(at).st_dev != dev:
                    break
                if name.swapcase() != name:
                    found = os.path.samefile(at, os.path.join(up, name.swapcase()))
            except OSError:
                found = False if name.swapcase() != name else None
            at = up
        _FOLDS[dev] = sys.platform in ("darwin", "win32") if found is None else found
    return _FOLDS[dev]


_FOLDS: dict = {}


_LOOK = threading.local()


@contextlib.contextmanager
def state_link_check():
    """Share only the state inode index across one command's sources or both scans of a bench snapshot."""
    if hasattr(_LOOK, "state_links"):
        yield
        return
    _LOOK.state_links = {}
    try:
        yield
    finally:
        del _LOOK.state_links


def _once(fn):
    """A look at a path, made once within one check of a list (_one_look): the fences ask the same of the same
    paths many times over, and the disk does not change under one check."""
    def look(path):
        memo = getattr(_LOOK, "memo", None)
        if memo is None:
            return fn(path)
        key = (fn.__name__, path)
        if key not in memo:
            memo[key] = fn(path)
        return memo[key]
    look.__name__, look.__doc__ = fn.__name__, fn.__doc__
    return look


def _one_look(fn):
    """A check of a whole list, during which each path is looked at once (_once)."""
    def check(*args, **kw):
        if getattr(_LOOK, "memo", None) is not None:
            return fn(*args, **kw)
        _LOOK.memo = {}
        try:
            return fn(*args, **kw)
        finally:
            _LOOK.memo = None
    check.__name__, check.__doc__ = fn.__name__, fn.__doc__
    return check


@_once
def _name_stat(path: str):
    """A name's metadata, shared with the page's built-in list during one settings load; no file read."""
    try:
        return os.lstat(path)
    except (OSError, ValueError):
        return None


@_once
def _seen(path: str) -> tuple:
    """A full path as the disk sees it: which file its deepest existing folder is (os.stat, so through links
    and in any spelling), and the names below that do not exist, in one case where the volume ignores case."""
    rest = []
    while True:
        try:
            st = os.stat(path)
            break
        except (OSError, ValueError):
            up, name = os.path.split(path)
            if up == path:  # the top, however it is spelled
                return (0, 0, tuple(reversed(rest)))
            path = up
            rest.append(name)
    if rest and _folds(path, st):
        rest = [unicodedata.normalize("NFD", n).casefold() for n in rest]
    return (st.st_dev, st.st_ino, tuple(reversed(rest)))


# macOS keeps what is not the system's on a volume of its own, mounted here: /System/Volumes/Data/Users/me is
# /Users/me. Its root is another file than /, so going up from a folder spelled from / never meets it
DATA = "/System/Volumes/Data"


def _plain(path: str) -> str:
    """A full path with . and .. and doubled slashes gone: one slash at its start too (normpath keeps two)."""
    return "/" + os.path.normpath(path).lstrip("/")


def _builtin_above(entry: str, path: str) -> bool:
    """Whether an existing built-in entry is the path or above it. An existing executable cannot be below a missing
    entry. For existing entries, stat follows a link and its inode is enough to compare with the program's named and
    resolved ancestors. This reuses the page's lstat results rather than resolving every missing built-in path."""
    info = _name_stat(entry)
    if info is not None and stat.S_ISLNK(info.st_mode):
        try:
            info = os.stat(entry)
        except OSError:
            info = None
    return info is not None and (info.st_dev, info.st_ino, ()) in _chain(path)


@_one_look
def server_home_overlap(home: str) -> str:
    """Adapters reopen their sign-in folder, including any built-in denials it contains."""
    for base in run_homes()[1:]:
        for name in (".claude", *home_secrets()):
            entry = os.path.join(base, name)
            if _overlaps(home, entry):
                return entry
    return ""


class _AdapterFences:
    """The settings fences the adapter kinds (ADAPTER_KINDS) share on their program and their sign-in folder, as
    the write list sees paths (links and case included); codex_problems and antigravity_problems call them in their
    own order, with their own checks between. Missing paths are compared below their deepest existing ancestor,
    so a removed program or login folder does not prevent loading a desk. Each problem carries reason, the kind."""

    def __init__(self, name: str, pv: dict, s: dict, root, reason: str):
        self.name, self.pv, self.s, self.root, self.reason = name, pv, s, root, reason
        self.problems, self.paths = [], {}
        self.own = _plain(account_home())
        # Use the whole saved list, including hansa hide's additions and entries a run might leave out.
        denied = s.get("workers_may_not_read", [])
        self.denied = [x for x in denied if isinstance(x, str) and x.startswith("/")] if isinstance(denied, list) else []

    @staticmethod
    def same_as(a, b):
        # Unlike _as_written, explain case-only matches too, and either direction of an overlap.
        # (path, the folder it is the same as), or None when the two are spelled alike.
        if _plain(a) in _ups(b) or _plain(b) in _ups(a):
            return None
        for path, other in ((a, b), (b, a)):
            seen = {_seen(v) for v in _forms(path)}
            for form in dict.fromkeys([_plain(other), *sorted(_forms(other))]):
                u = next((u for u in _ups(form) if _seen(u) in seen), "")
                if u:
                    return path, u
        return None

    def problem(self, field, why, other="", rule="", **values):
        # rule and its values let the page word the refusal in its own languages (validationCodex).
        pv = self.pv
        alias = self.same_as(pv[field], other) if other else None
        self.problems.append(SettingsProblem(f"provider {self.name}: {field} {why}"
                                             + (f" ({alias[0]} is the same folder as {alias[1]})" if alias else ""),
                                             "field_rule", field=field, reason=self.reason, provider=self.name,
                                             rule=rule, **values, **({"alias": list(alias)} if alias else {})))

    def full_paths(self, fields, optional=()):
        """Each field must be a full path without control characters; an optional one may be ''."""
        for field in fields:
            value = self.pv.get(field, "")
            if field in optional and value == "":
                continue
            if not isinstance(value, str) or not value.startswith("/") or _has_control(value):
                self.problem(field, "must be a full path starting with /, without control characters", rule="path")
            else:
                self.paths[field] = value

    def home(self, field: str, folder: str, what: str, rule: str):
        """The sign-in folder: not the account's home folder or above it, not in or at the account's own folder of
        the program (folder, under the account's home: what, rule), no overlap with a lane's repository, the desk's
        folder or the worktrees folder."""
        home, pv, own = self.paths.get(field), self.pv, self.own
        if not home:
            return
        if _above(home, own):
            self.problem(field, f"cannot be {pv[field]}: it is {own}, the account's home folder, or above it", own,
                         "account_home", value=pv[field], path=own)
        if _above(os.path.join(own, folder), home):
            self.problem(field, f"cannot be {pv[field]}: it is inside or equals {own}/{folder}, {what}",
                         os.path.join(own, folder), rule, value=pv[field], path=os.path.join(own, folder))
        fenced = [(repo, f"lane {lane}'s repository", {"place": "lane", "lane": lane})
                  for lane, repo in lane_repos(self.s) if repo.startswith("/")]
        if entry := server_home_overlap(home):
            fenced.append((entry, "which workers may not read", {"place": "denied"}))
        if self.root:
            # Give the worktrees fence its own name even though it is inside the desk.
            fenced = [(str(Path(self.root) / "worktrees"), "the worktrees folder", {"place": "worktrees"}),
                      (str(self.root), "the desk's folder", {"place": "desk"}), *fenced]
        for path, what_place, place in fenced:
            if _overlaps(home, path):
                self.problem(field, f"{pv[field]} overlaps {path}, {what_place}", path, "overlaps",
                             value=pv[field], path=path, **place)

    def home_denied(self, field: str):
        """The sign-in folder is not strictly inside, nor strictly above, an entry of what workers may not read."""
        home = self.paths.get(field)
        for entry in self.denied:
            # Both directions mean equal; exactly one means strictly inside, in either direction.
            if home and _above(home, entry) != _above(entry, home):
                self.problem(field, f"{self.pv[field]} overlaps {entry}, which workers may not read", entry, "overlaps",
                             value=self.pv[field], path=entry, place="denied")

    def other_kinds(self, field: str):
        """The sign-in folder does not equal, sit inside or sit above the sign-in folder (home_field) of a provider of
        another adapter kind: each adapter opens its own home to its runs, so a run of one kind would read the
        other kind's sign-in. Providers of one kind may share a home; an entry with `connection` is of the kind of
        the entry it names, and holds no folder of its own."""
        home, kind = self.paths.get(field), self.reason  # the kind checked, also for a draft entry with no kind yet
        if not home:
            return
        for n, other in (self.s.get("providers") or {}).items():
            theirs_kind = adapter_kind(other)
            if n == self.name or not theirs_kind or other.get("kind") == kind or "connection" in other:
                continue
            their_field = theirs_kind["home_field"]
            theirs = other.get(their_field)
            if isinstance(theirs, str) and theirs.startswith("/") and not _has_control(theirs) and _overlaps(home, theirs):
                self.problem(field, f"{self.pv[field]} overlaps {theirs}, the {their_field} of provider {n}: a sign-in "
                                    "folder may not be, be inside or be above one of another kind, whose runs would "
                                    "read this one's sign-in", theirs, "other_kind_home", value=self.pv[field],
                             path=theirs, other_provider=n, other_field=their_field, other_kind=other.get("kind"))

    def program_denied(self) -> list:
        """What a program may not be run from besides the principal's list and its own sign-in folder: the desk, the
        desks' list, the other desks, and every provider's sign-in folder (an adapter kind's, or Claude Code's).
        Providers may share a home, but may not run a program from inside one."""
        s, root, out = self.s, self.root, []
        if root:
            repos = [r for _, r in lane_repos(s) if r.startswith("/")]
            out += [str(root), str(desks_file().parent),
                    *(d for d in other_desks(root) if not any(_above(d, r) for r in repos)),
                    *holding_desks_parts(root, repos)]
        for n, provider in connected_providers(s).items():
            if not isinstance(provider, dict):
                continue
            if kind := adapter_kind(provider):
                at = provider.get(kind["home_field"])
            elif isinstance(provider.get("config_dir", ""), str):
                at = str(claude_home(Path(root or "/") / ".hansa", n, provider))
            else:
                at = None
            if isinstance(at, str) and at.startswith("/"):
                out.append(at)
        return out

    def inside(self, field: str, entries, also=None):
        """The field's path is not inside or equal to any of the entries; also(entry), when given, is asked of
        each entry it is not inside."""
        for entry in dict.fromkeys(entries):
            if _above(entry, self.paths[field]):
                self.problem(field, f"{self.pv[field]} is inside or equals {entry}, which workers may not read", entry,
                             "inside_denied", value=self.pv[field], path=entry)
            elif also:
                also(entry)

    def builtins(self, field: str, skip=None, also=None):
        """The program is not inside or equal to a built-in entry (~/.claude and home_secrets), as it resolves when
        it is an executable file; skip(entry) leaves an entry out, also(entry, executable) is asked of the rest it
        is not inside."""
        program = self.paths[field]
        executable = bool(program and os.path.isfile(program) and os.access(program, os.X_OK))
        entries = (os.path.join(h, n) for h in run_homes(own=self.own) for n in (".claude", *home_secrets()))
        for entry in entries:
            if skip and skip(entry):
                continue
            if (_builtin_above(entry, program) if executable else _above(entry, program)):
                self.problem(field, f"{self.pv[field]} is inside or equals {entry}, which workers may not read", entry,
                             "inside_denied", value=self.pv[field], path=entry)
            elif also:
                also(entry, executable)


@_one_look
def codex_problems(name: str, pv: dict, s: dict, root=None) -> list:
    """Settings fences for a future Codex run, as the write list sees paths (links and case included): the fences
    the adapter kinds share (_AdapterFences), with Codex's own fields and its exception for ~/.codex/packages.
    Missing paths are compared below their deepest existing ancestor, so a removed program, login folder
    or CA does not prevent loading a desk. Runtime checks belong to the future Codex run path."""
    f = _AdapterFences(name, pv, s, root, "codex")
    problem, paths = f.problem, f.paths
    f.full_paths(("codex_path", "codex_home", "ca_file"), optional=("ca_file",))
    if pv.get("web_search") not in ("disabled", "cached", "live"):
        problem("web_search", "must be disabled, cached or live", rule="web_search")
    features = pv.get("disabled_features")
    if not isinstance(features, list) or not all(isinstance(x, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", x)
                                                 for x in features):
        problem("disabled_features", "must be a list of plain feature names (letters, digits, '_' and '-')", rule="features")
    f.home("codex_home", ".codex", "the account's Codex folder", "account_codex")
    home = paths.get("codex_home")
    own = f.own
    packages = os.path.join(own, ".codex", "packages")
    program = paths.get("codex_path", "")
    package_target, program_target = resolved(packages), resolved(program) if program else ""
    packaged = bool(package_target and program_target and _above(package_target, program_target))
    codex_target = resolved(os.path.join(own, ".codex"))
    # A packages symlink cannot turn the exception into a grant over the enclosing .codex or a sibling.
    package_scope = bool(codex_target and package_target and not _above(package_target, codex_target)
                         and (not package_target.startswith(codex_target.rstrip("/") + "/")
                              or package_target == os.path.join(codex_target, "packages")
                              or package_target.startswith(os.path.join(codex_target, "packages") + "/")))
    package_parents = {}

    def inside_packages(entry):
        # Missing descendants of packages are still protected. Follow their existing ancestor once,
        # including a parent linked into packages; never open or scan a built-in folder.
        if entry not in package_parents:
            up = os.path.dirname(entry)
            package_parents[entry] = (_above(packages, entry) if _name_stat(entry) is not None else
                                      inside_packages(up) if up != entry else False)
        return package_parents[entry]
    f.home_denied("codex_home")
    f.other_kinds("codex_home")
    # These run fences must also refuse an unusable program at save time. In particular, a packages
    # symlink must not grant access to a desk or another provider's login. Keep the home rules above:
    # providers may share a home, but may not run a program from inside one.
    program_denied = f.program_denied()
    for field in ("codex_path", "ca_file"):
        if field not in paths:
            continue

        def packages_overlap(entry, field=field):
            if field == "codex_path" and packaged and _overlaps(entry, packages):
                problem(field, f"{pv[field]}'s packages folder overlaps {entry}, which workers may not read", entry, "overlaps",
                        value=pv[field], path=entry, place="denied")
        f.inside(field, [*f.denied, *([pv["codex_home"]] if home else []),
                         *(program_denied if field == "codex_path" else [])], also=packages_overlap)
        if field == "codex_path":
            # The adapter opens only packages for a program resolving there. Every other built-in stays
            # closed, including a different secret reached by a packages symlink.
            def builtin_packages(entry, executable):
                if packaged and ((_builtin_above(entry, packages) or inside_packages(entry)) if executable
                                 else _overlaps(entry, packages)):
                    problem("codex_path", f"{pv['codex_path']}'s packages folder overlaps {entry}, which workers may not read",
                            entry, "overlaps", value=pv["codex_path"], path=entry, place="denied")
            f.builtins("codex_path", skip=lambda entry: packaged and package_scope and entry == os.path.join(own, ".codex"),
                       also=builtin_packages)
    return f.problems


@_one_look
def antigravity_problems(name: str, pv: dict, s: dict, root=None) -> list:
    """Settings fences for an Antigravity run (contrib/antigravity): the fences the adapter kinds share
    (_AdapterFences) on antigravity_path and antigravity_home, with the account's ~/.gemini, where agy keeps its
    own sign-in, in the place of Codex's ~/.codex, and no exception like Codex's packages."""
    f = _AdapterFences(name, pv, s, root, "antigravity")
    f.full_paths(("antigravity_path", "antigravity_home"))
    f.home("antigravity_home", ".gemini", "the account's Gemini folder, where agy keeps its own sign-in",
           "account_gemini")
    f.home_denied("antigravity_home")
    f.other_kinds("antigravity_home")
    if "antigravity_path" in f.paths:
        home = f.paths.get("antigravity_home")
        f.inside("antigravity_path", [*f.denied, *([pv["antigravity_home"]] if home else []), *f.program_denied()])
        f.builtins("antigravity_path")
    return f.problems


@_once
def _ups(path: str) -> list:
    """A full path and each folder above it, up to /, as spelled. It ends for any path."""
    out, at = [], _plain(path)
    while True:
        out.append(at)
        up = os.path.dirname(at)
        if up == at or len(up) >= len(at):
            return out
        at = up


def _off_data(path: str) -> str:
    """A full path under macOS's data volume as the path from /; '' for any other."""
    path = _plain(path)
    for at in _ups(path):
        try:
            if os.path.samefile(at, DATA):
                return _plain("/" + path[len(at):])
        except (OSError, ValueError):
            pass
    return ""


def resolved(path: str) -> str:
    """A path with its links resolved; '' when the system does not say where they lead: a folder on the way that
    this account may not look into (/proc/1/root on Linux, but for root: Python before 3.10 raises there), or a
    loop of links."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError, RuntimeError):
        return ""


def unresolved_why(path: str) -> str:
    """'' for a path whose links can be followed; otherwise, in a line, why hansa refuses it: what the path
    opens cannot be checked."""
    return "" if resolved(path) else ("hansa cannot follow its links to see where it leads (a folder on the way "
                                      "cannot be looked into), so it cannot check what it would open")


@_once
def _forms(path: str) -> set:
    """A full path as given and with links resolved (as given only, when they cannot be followed: a list that
    opens refuses such a path itself, unresolved_why; the deny list keeps it); on macOS, one under the data volume also as the path from /."""
    out = {_plain(w) for w in (path, resolved(path)) if w}
    if sys.platform == "darwin":
        out |= {w for w in map(_off_data, out) if w}
    return out


def _mac_fence(home: str) -> list:
    """On macOS: the data volume and the folders above it hold everything, the home folder too; /Volumes
    holds a link to / and /.vol reaches any folder by its number; ~/Library holds the keychains, apps' own
    data and what runs at login. A lane's write list takes nothing in ~/Library: its
    Caches hold what runs outside the sandbox, such as apps' updaters and what brew installs from."""
    if sys.platform != "darwin":
        return []
    lib = os.path.join(home, "Library")
    held = f"it would open {lib}, which holds the keychains, apps' own data and what runs at login"
    return [(DATA, _above, f"it would open {DATA}, the volume macOS keeps everything on, the home folder too"),
            ("/Volumes", _above, "it would open /Volumes, which holds every volume, the one with the home folder too "
                                 "(a folder on another volume, such as /Volumes/Build/cache, can be listed)"),
            ("/.vol", _overlaps, "it would open /.vol, where macOS reaches any folder by its number, the home folder too"),
            (lib, _overlaps, f"{held}, and caches shared with what runs outside the sandbox (nothing in it can "
                             f"be listed; {OWN_FOLDER})")]


# Other names for the whole disk. Some systems reach any folder under a folder at the top: macOS by path under
# /.nofollow and /.resolve, by number under /.vol, and under /System/Volumes/Data; Linux under /proc/<pid>/root.
# Each is another file than /, so going up from a fenced folder never meets it. The class is refused, not the
# names: a first folder below / that is hidden, and the system's own folders. None is a place for a header
# library or a build cache.
SYSTEM_TOPS = ("/System", "/dev", "/proc", "/sys")
#
# What the fences cannot see: a folder is known as a fenced one (or one above it) when it is the same file, by
# device and number, as a folder met going up from the fenced one's path. The same disk mounted a second time
# somewhere else with a root that is another file (another mount of the volume, a bind mount or a share of it
# that the system shows under another device or number, a subvolume or a snapshot) is not known: a folder
# listed there opens what is under it. The coordinator can put a lane's write list there only if such a
# mount already exists on the machine.


# What a refusal of a cache folder says to list instead
ELSEWHERE = "a cache folder goes elsewhere, such as a tools folder of the desk's, another volume or /tmp"
DESK_CACHE = "~/hansa-cache/<desk>/<lane>/<tool>"  # <desk>: the last two folders joined by -, e.g. shop-desk
OWN_FOLDER = (f"give the lane a folder of its own, such as {DESK_CACHE}, and point the tool there with "
              "the lane's env: PIP_CACHE_DIR, npm_config_cache, UV_CACHE_DIR, CARGO_HOME, GRADLE_USER_HOME and the like")


def _top_hidden(path: str, _=None) -> bool:
    """Whether the first folder below / of a full path, as given or where its link leads, is hidden."""
    return any(v.startswith("/.") for v in _forms(path))


def _top_fence() -> list:
    """The folders at the top that are other names for the whole disk, or the system's own."""
    out = [("/", _top_hidden, "its first folder below / is hidden (its name starts with a dot): such a folder "
                              "can be another name for the whole disk, as /.vol, /.nofollow and /.resolve are on macOS")]
    out += [(d, _overlaps, f"it is {d} or inside it, the system's own, where the whole disk can be reached under "
                           "another name") for d in SYSTEM_TOPS]
    if sys.platform == "darwin":
        out.append(("/Library/Keychains", _overlaps, "it would open /Library/Keychains, the machine's keychains"))
    return out


# Characters that show as nothing, or as a plain space, and are not format characters (those are refused by
# their class, as are the spaces other than the plain one): the fillers, the blank braille pattern, the
# variation selectors and the others Unicode says to leave out when it has no glyph for them
INVISIBLE = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x2800, 0x2800),
             (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
             (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))


def _invisible(c: str) -> bool:
    """Whether a character is invisible or changes direction: a Unicode format character (such as U+200B,
    U+202E or U+FEFF), a space other than the plain one (such as the no-break space U+00A0), or a filler."""
    cat = unicodedata.category(c)
    return cat == "Cf" or (cat == "Zs" and c != " ") or any(a <= ord(c) <= b for a, b in INVISIBLE)


def _has_format(path: str) -> bool:
    """Whether a full path, as given or where its link leads, has an invisible or direction-changing
    character: it would not read as what it is."""
    return any(_invisible(c) for v in _forms(path) for c in v)


FORMAT_WHY = ("a name in it (or where its link leads) has an invisible or direction-changing character, so it "
              "does not read as what it is")


def stored(path: str) -> str:
    """A full path in the spelling the disk stores: each name that exists as its folder lists it (the case
    kept where the disk ignores case). Links are not followed."""
    out = "/"
    for name in _plain(path).split("/"):
        if not name:
            continue
        try:
            names = os.listdir(out)
            if name not in names:
                me = os.lstat(os.path.join(out, name))
                fold = lambda n: unicodedata.normalize("NFD", n).casefold()
                for n in [n for n in names if fold(n) == fold(name)] or names:
                    st = os.lstat(os.path.join(out, n))
                    if (st.st_dev, st.st_ino) == (me.st_dev, me.st_ino):
                        name = n
                        break
        except OSError:
            pass
        out = os.path.join(out, name)
    return out


@_once
def _chain(path: str) -> set:
    """A full path and each folder above it, as the disk sees them."""
    return {_seen(u) for v in _forms(path) for u in _ups(v)}


def _above(a: str, b: str) -> bool:
    """Whether full path a is b or a folder above it, as the disk sees them: in any spelling, case the volume
    ignores, or through a link."""
    return any(_seen(v) in _chain(b) for v in _forms(a))


def _overlaps(a: str, b: str) -> bool:
    """Whether one of two full paths is the other or inside it."""
    return _above(a, b) or _above(b, a)


def _as_written(path: str, f: str, why: str) -> str:
    """A fence's refusal of a full path, naming the fenced folder as the path spells it when the fence names it
    through a link: /usr/lib/x is in /lib where /lib is a link to /usr/lib. (Where the path itself goes through
    a link, the fence's name is where it leads.)"""
    pre, fold = f"it would open {f}", lambda n: unicodedata.normalize("NFD", n).casefold()
    if not why.startswith(pre) or not f.startswith("/"):
        return why
    at = _seen(_plain(f))
    u = next((u for u in _ups(_plain(path)) if _seen(u) == at), "")
    if not u or fold(u) == fold(_plain(f)) or _plain(resolved(u) or "/") != u:  # the same name; or u is the link
        return why
    return f"it would open {u} (the same folder as {f}){why[len(pre):]}"


# What describes a provider's connection; an entry with `connection` takes these (and the key) from the entry it
# names, and holds only CONNECTION_OWN itself.
def connection_fields() -> tuple:
    """CONNECTION_FIELDS as the adapter kinds (ADAPTER_KINDS) now are."""
    return tuple(dict.fromkeys(("kind", "base_url", "config_dir", *(f for e in ADAPTER_KINDS.values() for f in e["fields"]))))


CONNECTION_FIELDS = connection_fields()
CONNECTION_OWN = ("connection", "model", "effort", "note")


def provider_entry(s: dict, name: str):
    """The provider entry as runs and checks use it. An entry with `connection` gets the named entry's connection
    fields with its own model, effort and note (and keeps `connection`, which names the entry holding its key: key_name).
    Any other entry, or one whose connection is not valid (validate refuses it), as written; None when not there."""
    provs = s.get("providers") if isinstance(s, dict) and isinstance(s.get("providers"), dict) else {}
    p = provs.get(name)
    if not isinstance(p, dict) or "connection" not in p:
        return p
    base = provs.get(p["connection"]) if isinstance(p["connection"], str) else None
    if not isinstance(base, dict) or "connection" in base or p["connection"] == name:
        return p
    return {**{k: copy.deepcopy(v) for k, v in base.items() if k in connection_fields()},
            **{k: p[k] for k in CONNECTION_OWN if k in p}}


def connected_providers(s: dict) -> dict:
    """Every provider entry by name, as provider_entry gives it."""
    provs = s.get("providers") if isinstance(s, dict) and isinstance(s.get("providers"), dict) else {}
    return {n: provider_entry(s, n) for n in provs}


def key_name(name: str, p) -> str:
    """Whose secrets/<name>.key a provider's runs use: the entry its `connection` names, else its own. p: its entry,
    as written or as provider_entry gives it."""
    c = p.get("connection") if isinstance(p, dict) else None
    return c if isinstance(c, str) and c else name


def connection_users(s: dict, name: str) -> list:
    """The entries whose `connection` names this one."""
    provs = s.get("providers") if isinstance(s, dict) and isinstance(s.get("providers"), dict) else {}
    return sorted(n for n, p in provs.items() if isinstance(p, dict) and p.get("connection") == name and n != name)


def claude_home(state_dir, name: str, p: dict) -> Path:
    """Where Claude Code keeps a provider's login or settings, and its session records."""
    if p.get("kind") == "subscription":
        return Path(p.get("config_dir") or os.path.expanduser("~/.claude"))
    return Path(state_dir) / f"claude-{name}"


def release_file_ok(pattern: str) -> bool:
    """A release_files entry: a path or glob relative to the repository, on one line, without spaces."""
    parts = pattern.split("/")
    return (bool(pattern) and len(pattern) <= 300 and not pattern.startswith("/") and ".." not in parts
            and not any(c.isspace() for c in pattern) and not _has_control(pattern) and all(parts))


def _glob_re(pattern: str) -> str:
    """A release_files glob as a regular expression on a path relative to the repository: * and ? within one
    folder's name, [...] a class, **/ any folders (none too), /** everything below, ** alone anything."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[" and "]" in pattern[i + 2:]:
            end = pattern.index("]", i + 2)
            body = pattern[i + 1:end].replace("\\", "\\\\").replace("[", "\\[")
            out.append("[" + ("^" + body[1:] if body[0] in "!^" else body) + "]")
            i = end + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def release_files_in(files, patterns) -> list:
    """The files (paths relative to the repository) that one of a lane's release_files names, in their order."""
    pats = [re.compile(_glob_re(x)) for x in patterns or [] if isinstance(x, str) and x]
    return [f for f in dict.fromkeys(files) if f and any(r.fullmatch(f) for r in pats)]


def lane_place(ln) -> tuple | None:
    """The repository (resolved) and base branch a lane merges into; None for a lane without a repository."""
    if not isinstance(ln, dict) or not isinstance(ln.get("repo"), str):
        return None
    return str(Path(ln["repo"]).expanduser().resolve()), str(ln.get("base") or "main")


def release_files_by_lane(lanes: dict, ln) -> dict:
    """The release_files of every lane that merges into the same repository and base as ln, by lane name; lanes
    without any are left out."""
    at = lane_place(ln)
    if at is None or not isinstance(lanes, dict):
        return {}
    return {name: [x for x in other["release_files"] if isinstance(x, str) and x]
            for name, other in sorted(lanes.items())
            if isinstance(other, dict) and isinstance(other.get("release_files"), list) and other["release_files"]
            and lane_place(other) == at}


def shared_release_files(lanes: dict, ln) -> list:
    """Every entry of release_files on ln's repository and base, whichever lane lists it, sorted, each once."""
    return sorted({x for files in release_files_by_lane(lanes, ln).values() for x in files})


def lane_targets(ln) -> dict:
    """A lane's release targets, by name: its named ones (targets), or else its release command as its one unnamed
    target, named ""; each {command, timeout_min?, after?}. Empty when it has neither."""
    if not isinstance(ln, dict):
        return {}
    named = ln.get("targets")
    if isinstance(named, dict) and named:
        return {k: v for k, v in named.items() if isinstance(v, dict)}
    cmd = ln.get("release")
    return {"default": {"command": cmd}} if isinstance(cmd, str) and cmd.strip() else {}


def merge_targets_problem(name: str, ln: dict) -> str:
    """Old or hand-edited merge lanes may still have targets: name them and how to remove them."""
    targets = lane_targets(ln) if ln.get("merge_lane") else {}
    return (f"lane {name}: a merge lane releases nothing but has release targets {', '.join(sorted(targets))}; "
            "take them out: " + "; ".join(f"hansa lane target {name} {t} none" for t in sorted(targets))) if targets else ""


def migrate_releases(s: dict) -> None:
    """Read the former unnamed target as default, without writing settings or announcing a change."""
    lanes = s.get("lanes")
    moved = {}
    for name, ln in lanes.items() if isinstance(lanes, dict) else []:
        if (isinstance(ln, dict) and isinstance(ln.get("targets", {}), dict)
                and "default" not in ln.get("targets", {}) and isinstance(ln.get("release"), str)
                and ln["release"].strip()):
            moved[name] = ln.pop("release")
            ln["targets"] = {**ln.get("targets", {}), "default": {"command": moved[name]}}
    listed = s.get("releases_without_asking")
    for entry in listed if isinstance(listed, list) else []:
        if (isinstance(entry, dict) and entry.get("target", "") == "" and isinstance(entry.get("lane"), str)
                and entry["lane"] in moved
                and entry.get("command", entry.get("release", "")) == moved[entry["lane"]]):
            entry["target"] = "default"


def target_name(target) -> str:
    """How a release target is named in words: 'target NAME', or '' for a lane's unnamed one."""
    return f"target {target}" if target else ""


def target_problems(ln: dict, lane: str = "L") -> list:
    """What is wrong with a lane's named release targets, in words. lane: its name, for the commands named."""
    named = ln.get("targets", {})
    if not isinstance(named, dict) or len(named) > MAX_TARGETS:
        return [f"targets must be an object of up to {MAX_TARGETS} release targets by name"]
    p = []
    # loaded and saved settings have had it made target default (migrate_releases), unless that name was taken
    if named and isinstance(ln.get("release"), str) and ln["release"].strip():
        p.append("has a release command, saved before targets had names, beside a release target named default, "
                 f"the name hansa gives that command: take target default out (hansa lane target {lane} default none) "
                 "and the release command becomes target default, to keep, change (hansa lane target "
                 f"{lane} default \"<command>\") or take out the same way")
    for name, t in named.items():
        at = f"release target {name}"
        if not isinstance(name, str) or not NAME.match(name):
            p.append(f"{at}: use lowercase letters, digits and '-'")
        if not isinstance(t, dict):
            p.append(f"{at}: must be an object with command, and optionally timeout_min, after, fixed, after_merge_min, about, watch and watch_timeout_min")
            continue
        extra = set(t) - set(TARGET_FIELDS)
        if extra:
            p.append(f"{at}: unknown field(s): {', '.join(sorted(map(str, extra)))}")
        cmd = t.get("command")
        if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > 1000:
            p.append(f"{at}: command must be one shell command line (up to 1000 characters)")
        if "about" in t and (not isinstance(t["about"], str) or len(t["about"]) > 120 or _has_control(t["about"])):
            p.append(f"{at}: about must be one line of text, up to 120 characters")
        p += _number_field_problems(at, t, TARGET_FIELD_SPECS, "timeout_min")
        if "watch" in t and (not isinstance(t["watch"], str) or not t["watch"].strip() or len(t["watch"]) > 1000):
            p.append(f"{at}: watch must be one shell command line (up to 1000 characters)")
        p += _number_field_problems(at, t, TARGET_FIELD_SPECS, "watch_timeout_min", "after_merge_min")
        if "after_merge_min" in t and t.get("after"):
            p.append(f"{at}: --after-merge cannot be set on a target with --after")
        if "fixed" in t and t["fixed"] is not True:
            p.append(f"{at}: fixed must be true (or left out)")
        named_base = t.get("fixed") is True and isinstance(cmd, str) and names_branch(cmd, ln.get("base") or "main")
        if named_base:
            p.append(f"{at}: runs from a fixed checkout of the release's commit, but its command names the base "
                     f"branch ({named_base}), which by the time it runs may have moved past the commit the principal "
                     "saw; name the commit instead: $HANSA_RELEASE_COMMIT (git push origin "
                     f"\"$HANSA_RELEASE_COMMIT:refs/heads/{ln.get('base') or 'main'}\", say), or HEAD")
        after = t.get("after")
        if after is not None and (not isinstance(after, str) or after == name or after not in named):
            p.append(f"{at}: after must name another release target of the same lane")
    for name in named:  # an order that comes back to where it began can never be kept
        seen, at = {name}, named.get(name)
        while isinstance(at, dict) and isinstance(at.get("after"), str) and at["after"] in named:
            if at["after"] in seen:
                p.append(f"release target {name}: the order of targets (after) goes round in a circle")
                break
            seen.add(at["after"])
            at = named.get(at["after"])
    return p


def names_branch(command: str, branch: str) -> str:
    """The word of a command line that names the branch as what to read or send (main, refs/heads/main, the source
    side of main:dest, and any of these followed by git's revision syntax: main~0, main^{commit}, main@{0}), '' for
    none; naming it only as where to send (HEAD:main, $X:refs/heads/main) is not reading it. Only the command line
    itself is read: a variable it expands or a script it runs is not looked into."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        words = command.split()
    for w in words:
        src = re.split(r"[~^]|@\{", w.lstrip("+").split(":", 1)[0], maxsplit=1)[0]
        if src in (branch, f"refs/heads/{branch}", f"heads/{branch}"):
            return w
    return ""


def _listed_ok(x) -> bool:
    """An entry of releases_without_asking: a lane name (its unnamed target) or {lane, target} as the page sends
    it, or as recorded when the page saved it."""
    if isinstance(x, str):
        return bool(NAME.match(x))
    return (isinstance(x, dict) and set(x) <= set(LISTED_KEYS) and isinstance(x.get("lane"), str)
            and bool(NAME.match(x["lane"])) and isinstance(x.get("target", ""), str)
            and (x.get("target", "") == "" or bool(NAME.match(x["target"])))
            and all(isinstance(x.get(k, ""), str) and len(x.get(k, "")) <= (MAX_LISTED_FILES if k == "release_files"
                                                                          else 4000) for k in (*LISTED_AS, "release"))
            and isinstance(x.get("outside", []), list)
            and all(isinstance(f, dict) and set(f) <= {"path", "sha256", "why", "why_zh"}
                    and isinstance(f.get("path"), str) and all(isinstance(v, str) for v in f.values())
                    for f in x.get("outside", []))
            and push_to_ok(x.get("push_to", {})))


def push_to_ok(push_to) -> bool:
    """A recorded push_to: {remote: [address, ...]}, as push_record gives it."""
    return (isinstance(push_to, dict) and len(push_to) <= 100
            and all(isinstance(k, str) and len(k) <= 400 and isinstance(v, list) and len(v) <= 100
                    and all(isinstance(a, str) and len(a) <= 4000 for a in v) for k, v in push_to.items()))


def git_env() -> dict:
    """The environment a release's commands run in, and hansa reads where they send with: the account's, without an
    agent's session and without any GIT_ variable, so the repository's own config (and the account's global and
    system config) decide alone."""
    return {k: v for k, v in without_session(os.environ).items() if not k.startswith("GIT_")}


def plain_git(repo, *args) -> str:
    """git's output in repo as a release command's git sees it (git_env); raises RuntimeError when it fails."""
    r = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=str(repo), env=git_env(),
                       capture_output=True, stdin=subprocess.DEVNULL)
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "replace")


def without_userinfo(address: str) -> str:
    """A push address without a user name or password: https://user:token@host/r.git is https://host/r.git, and
    user@host:r.git is host:r.git; a path is left as it is."""
    if "://" in address:
        try:
            parts = urllib.parse.urlsplit(address)
            if "@" in parts.netloc:
                return urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
            return address
        except ValueError:
            scheme, _, rest = address.partition("://")
            host, slash, path = rest.partition("/")
            return f"{scheme}://{host.rpartition('@')[2]}{slash}{path}"
    head = address.split("/", 1)[0]
    if "@" in head and ":" in head[head.rindex("@"):]:  # scp-like: [user[:password]@]host:path
        return address[head.rindex("@") + 1:]
    return address


PUSH_SETTINGS = ("remote.", "url.", "push.")


def push_record(repo, base: str = "") -> dict:
    """Where git push sends from the repository, read as a release command's git reads it (git_env: no GIT_
    variable): {push_to: for each remote, the addresses git remote get-url --push --all gives (pushurl, insteadOf
    and pushInsteadOf applied), without user names or passwords; push_config: a sha256 of the remote.*, url.*,
    push.* and branch.<base>.* settings from every config file git reads, which choose them}. Raises RuntimeError
    when git cannot read them."""
    keys = (*PUSH_SETTINGS, *((f"branch.{base}.",) if base else ()))
    settings = [entry for entry in plain_git(repo, "config", "--null", "--list").split("\0")
                if entry.split("\n", 1)[0].startswith(keys)]
    push_to = {}
    for remote in (name for name in plain_git(repo, "remote").split("\n") if name):
        push_to[remote] = [without_userinfo(a) for a in
                           plain_git(repo, "remote", "get-url", "--push", "--all", "--", remote).split("\n") if a]
    return {"push_to": push_to, "push_config": hashlib.sha256("\0".join(settings).encode()).hexdigest()}


def push_record_now(repo, base: str = "") -> dict:
    """push_record, or {push_to: {}, push_config: ''} when git cannot read it (which never matches a record)."""
    try:
        return push_record(repo, base)
    except (RuntimeError, OSError):
        return {"push_to": {}, "push_config": ""}


def push_text(push_to: dict) -> str:
    """Where each remote sends, in one line: 'origin https://host/r.git; mirror /srv/m.git'."""
    return "; ".join(f"{remote} {', '.join(addresses) or '(no address)'}"
                     for remote, addresses in sorted(push_to.items())) or "(no remote)"


def push_changed(then: dict, now: dict, base: str, since: tuple) -> tuple:
    """('', '') while where a release sends is as recorded in then (push_to, push_config); otherwise why not, in
    English and Chinese. since: (English, Chinese) of when it was recorded ('the list was saved', say)."""
    if not now.get("push_config"):
        return ("where it sends cannot be read now", "现在读不出它发往哪里")
    if then.get("push_to") != now["push_to"]:
        where = push_text(now["push_to"])
        return (f"where it sends changed since {since[0]}: now {where}", f"{since[1]}之后它发往的地址变了：现在是 {where}")
    if then.get("push_config") != now["push_config"]:
        names = f"remote.*, url.*, push.* or branch.{base}.*"
        return (f"the git settings that choose where it sends ({names}) changed since {since[0]}",
                f"{since[1]}之后决定它发往哪里的 git 设置（{names}）变了")
    return "", ""


def listed_as(ln: dict | None, target: str = "", lanes: dict | None = None) -> dict:
    """What the principal's list of releases without asking records of a lane's release target when the page saves
    it: the lane's repository and base branch, the target's command and outside files, the target it must follow
    ('' for none; all empty when there is no such lane), where git push sends from the repository (push_record) and
    the release_files of every lane (lanes: all of them) on that repository and base."""
    if not isinstance(ln, dict) or not isinstance(ln.get("repo"), str):
        return {"repo": "", "base": "", "command": "", "after": ""}
    t = lane_targets(ln).get(target or "default", {})
    files = outside.inspect(t.get("command") or "", ln["repo"])["outside"]
    base = str(ln.get("base") or "main")
    return {"repo": str(Path(ln["repo"]).expanduser().resolve()), "base": base,
            "command": str(t.get("command") or ""), "after": str(t.get("after") or ""),
            **({"watch": t["watch"]} if t.get("watch") else {}),
            **({"fixed": "yes"} if t.get("fixed") else {}),
            **({"outside": files} if files else {}),
            **push_record_now(ln["repo"], base),
            "release_files": " ".join(shared_release_files(lanes if isinstance(lanes, dict) else {}, ln))}


def listed_key(entry) -> tuple:
    """(lane, target) of an entry of the list; an entry without a target stands for the lane's unnamed one."""
    if isinstance(entry, str):
        return entry, ""
    if isinstance(entry, dict):
        return entry.get("lane"), entry.get("target", "")
    return None, None


def record_listed(listed, lanes: dict, before=()) -> list:
    """The page's save of the list: a lane name, or {lane, target}, it sends is recorded with what the lane and the
    target are now; an entry on the list before (before: the list as it was) is kept as it was, a bare lane name
    saved by an older page as much as a recorded entry: either is taken back in only when the page sends it as a
    tick ({lane, target}, as its button to take them back in does)."""
    if not isinstance(listed, list):
        return listed
    kept = [x for x in before if isinstance(x, str)] if isinstance(before, list) else []
    out = []
    for x in listed:
        fresh = (isinstance(x, str) and x not in kept) or (isinstance(x, dict) and set(x) <= {"lane", "target"})
        if fresh and _listed_ok(x):
            lane, target = listed_key(x)
            if isinstance(x, str):  # a new tick by lane name; an old saved bare name is kept above
                target = "default"
            x = {"lane": lane, "target": target, **listed_as(lanes.get(lane), target, lanes)}
        out.append(x)
    return out


def alert_files(command: str, root, fingerprint: bool = True) -> list:
    """The text files outside the desk's secrets/ that the alert command names, as seen from a run's own folder
    under secrets/alert-runs (outside.inspect: fingerprinted unless fingerprint is False)."""
    secrets = Path(root) / "secrets"
    return outside.inspect(command, secrets, fingerprint=fingerprint, directory=secrets / "alert-runs" / "run")["outside"]


def stamp_alert(given, before, root=None) -> object:
    """The page's save of the alert command: who saved it and when, and the fingerprints of the files outside the
    desk's secrets/ it names (outside, when there are any; root: the desk's), as hansa records them (not as the page
    sends them); kept as they were while the command is unchanged, unless the page sends the command alone (its
    button to save the alert command again does)."""
    if not isinstance(given, dict) or not isinstance(given.get("command", ""), str):
        return given  # refused by validate
    before = before if isinstance(before, dict) else {}
    cmd = given.get("command", "").strip()
    again = bool(cmd) and set(given) == {"command"}
    if cmd == (before.get("command") or "").strip() and not again:
        return {"command": cmd, **{k: before[k] for k in ("by", "at", "outside") if k in before}}
    files = alert_files(cmd, root) if cmd and root is not None else []
    return {"command": cmd, "by": "page", "at": now(), **({"outside": files} if files else {})}


def alert_unbound(s: dict, root) -> tuple:
    """('', '') while the alert command may carry one-time release codes: no command is set, or each text file
    outside the desk's secrets/ it names is as it was when the page saved it; otherwise why not (English, Chinese)."""
    a = s.get("alert") if isinstance(s.get("alert"), dict) else {}
    cmd = a.get("command").strip() if isinstance(a.get("command"), str) else ""
    if not cmd:
        return "", ""
    files = alert_files(cmd, root)
    saved = a.get("outside")
    if not (isinstance(saved, list) and all(isinstance(x, dict) and isinstance(x.get("path"), str) for x in saved)):
        path = next((f["path"] for f in files if f.get("sha256")), "")
        if not path:
            return "", ""
        return (f"the saved alert setting did not record the file {path} outside the desk's secrets/; "
                "save the alert command again on the page",
                f"保存的提醒设置没有记录工作台 secrets/ 外的文件 {path}；请在网页上重新保存提醒命令")
    path = outside.changed(saved, files)
    if path:
        return (f"the file {path} outside the desk's secrets/ changed since the alert command was saved on the page; "
                "save the alert command again on the page",
                f"网页保存提醒命令之后，工作台 secrets/ 外的文件 {path} 变了；请在网页上重新保存提醒命令")
    return "", ""


def listed_mismatch(s: dict, entry, zh: bool = False, now_as: dict | None = None) -> str:
    """'' while a release target on the principal's list of releases without asking is what it was when the page
    saved the list; otherwise what is no longer so (zh: in Chinese, for the page)."""
    lane, target = listed_key(entry)
    # a lane or target gone now is said as such first, whenever and however its entry was saved
    ln = s.get("lanes", {}).get(lane)
    if not ln:
        return f"工作线 {lane} 不在工作台上" if zh else f"lane {lane} is not on the desk"
    if target == "":
        return (f"这是工作线 {lane} 未命名发布的旧勾选：现在不涵盖任何发布目标；若要无需询问就发布，请重新勾选 default" if zh else
                f"an old tick for lane {lane}'s unnamed release: it covers no target now; "
                "tick default again if it should go out without asking")
    if target not in lane_targets(ln):
        if zh:
            return f"工作线 {lane} 现在没有发布目标 {target or 'default'}"
        return f"lane {lane} has no release target {target or 'default'} now"
    if not isinstance(entry, dict):
        return ("保存清单时 Hansa 还没记下各工作线的仓库、基础分支和发布命令" if zh else
                "the list was saved before hansa recorded each lane's repository, base branch and release command")
    if not entry.get("repo"):
        return f"保存清单时工作线 {lane} 还不在工作台上" if zh else f"lane {lane} was not on the desk when the list was saved"
    if now_as is None:
        now_as = listed_as(ln, target, s.get("lanes"))
    # an entry saved without after (before hansa recorded it) stands for a target that must follow none
    then = {**entry, "command": entry.get("command", entry.get("release", ""))}
    changed = [what for k, what in (("repo", ("repository", "仓库")), ("base", ("base branch", "基础分支")),
                                    ("command", ("release command", "发布命令")),
                                    ("watch", ("watch command", "发布监测命令")),
                                    ("after", ("order (the target it must follow)", "顺序（它要跟在哪个发布目标之后）")),
                                    ("fixed", ("way it runs (--fixed)", "运行方式（--fixed）")))
               if then.get(k, "") != now_as.get(k, "")]
    # an entry taken out of release_files (of any lane on this repository and base) lapses it; one added does not
    if set(str(entry.get("release_files", "")).split()) - set(str(now_as.get("release_files", "")).split()):
        changed.append(("release files", "发布文件"))
    if not changed:
        files = now_as.get("outside", [])
        if "outside" not in entry and any(f.get("sha256") for f in files):
            path = next(f["path"] for f in files if f.get("sha256"))
            return (f"清单没有记录仓库外的文件 {path}；请重新勾选" if zh else
                    f"the list did not record the outside file {path}; tick the target again")
        path = outside.changed(entry.get("outside", []), files)
        if path:
            return f"保存清单之后仓库外的文件 {path} 变了" if zh else f"outside file {path} changed since the list was saved"
        if "push_config" not in entry:
            return ("清单没有记录它发往哪里；请重新勾选" if zh else
                    "the list did not record where it sends; tick the target again")
        if "release_files" not in entry and now_as.get("release_files"):
            return ("清单没有记录这个仓库和基础分支的发布文件；请重新勾选" if zh else
                    "the list did not record the release files of its repository and base branch; "
                    "tick the target again")
        return push_changed(entry, now_as, now_as.get("base", ""), ("the list was saved", "保存清单"))[zh]
    return (f"保存清单之后它的{'和'.join(w[1] for w in changed)}变了" if zh else
            f"its {' and '.join(w[0] for w in changed)} changed since the list was saved")


def listed_targets(s: dict) -> list:
    """(lane, target) of each entry on the principal's list of releases without asking, as the page shows them."""
    listed = s.get("releases_without_asking") or []
    return [listed_key(x) for x in listed if isinstance(x, (str, dict))]


def message_problem(form) -> str:
    """'' for a commit_message or merge_message hansa can use ('' is unset); otherwise why not, in one line that
    names the placeholders."""
    if form == "":
        return ""
    why = ""
    if not isinstance(form, str):
        why = "must be text"
    elif len(form) > MAX_MESSAGE:
        why = f"must be up to {MAX_MESSAGE} characters"
    elif _has_control(form):
        why = "must be one line: it cannot hold a newline"
    else:
        try:
            names = [(f, spec, conv) for _, f, spec, conv in string.Formatter().parse(form) if f is not None]
        except ValueError:
            names, why = [], "has a { or } that opens or closes no placeholder (a brace itself is {{ or }})"
        bad = ["{" + f + (f"!{conv}" if conv else "") + (f":{spec}" if spec else "") + "}" for f, spec, conv in names
               if f not in ("task", "title", "lane") or spec or conv]
        if bad:
            why = f"has an unknown placeholder {bad[0]}"
        elif not why and not {"task", "title"} & {f for f, _, _ in names}:
            why = ("gives every task the same message, or an empty one: it needs {task} or {title}"
                   if form.strip() else "gives an empty message")
    return f"{why}; the placeholders are {MESSAGE_PLACES}" if why else ""


def identity_problem(v) -> str:
    """'' for an identity git can write as a commit's author and committer, Name <email> ('' is unset); otherwise
    why not, in a few words: a name and an email in angle brackets, with no newline and no < or > inside either."""
    if v == "":
        return ""
    if not isinstance(v, str):
        return "must be text: Name <email>"
    if len(v) > MAX_IDENTITY:
        return f"must be up to {MAX_IDENTITY} characters"
    if _has_control(v):
        return "must be one line: it cannot hold a newline or another control character"
    m = re.fullmatch(r"\s*(.*?)\s*<(.*)>\s*", v)
    if not m:
        return "must be a name and an email in angle brackets: Name <email>"
    name, email = m[1], m[2].strip()
    if "<" in name or ">" in name or "<" in email or ">" in email:
        return "cannot hold < or > inside the name or the email: Name <email>"
    if not name:
        return "needs a name before the <email>"
    if not email:
        return "needs an email inside the angle brackets"
    return ""


def parse_identity(v) -> tuple | None:
    """(name, email) of an identity identity_problem passes; None for one unset or bad."""
    if not v or identity_problem(v):
        return None
    m = re.fullmatch(r"\s*(.*?)\s*<(.*)>\s*", v)
    return m[1], m[2].strip()


def own_title(title: str) -> str:
    """A title without the " (retry of t0001)" a retry adds to it, including partial suffixes from older
    retries that cut titles at 80 characters. Used for follow-up titles and forms that name no task."""
    found = re.search(r" \(retry of t\d", title)
    if found:
        return title[:found.start()]
    cut = next((n for n in range(len(RETRY_OF), 1, -1) if title.endswith(RETRY_OF[:n])), 0) if len(title) == 80 else 0
    return title[:len(title) - cut]


def _message(ln, field: str, tid: str, title: str, lane: str) -> str | None:
    form = (ln or {}).get(field)
    if not form or message_problem(form):
        return None
    title = title if "{task}" in form.replace("{{", "") else own_title(title)
    return form.format(task=tid, title=title or "work", lane=lane or "")


def title_forms(ln) -> list:
    """The lane's commit_message and merge_message that put a task's title in what they make."""
    return [f for f in MESSAGE_FIELDS if isinstance((ln or {}).get(f), str) and (ln or {})[f]
            and not message_problem(ln[f])
            and any(n == "title" for _, n, _, _ in string.Formatter().parse(ln[f]))]


def message_fallback(ln, lane: str, field: str) -> str:
    """When a lane's commit_message or merge_message is set but cannot be used (written by hand in the settings
    file; hansa lane set refuses it), the line saying so: hansa uses its own message, task number included."""
    form = (ln or {}).get(field)
    if form is None or form == "" or not message_problem(form):
        return ""
    return (f"lane {lane}'s {field} {json.dumps(form, ensure_ascii=False)} {message_problem(form)}; hansa uses its "
            f"own message in its place, with the task number (set it right: hansa lane set {lane} {field} ...)")


def bad_messages(s: dict) -> list:
    """message_fallback of each lane's message forms, for hansa status while the setting is bad."""
    lanes = s.get("lanes") if isinstance(s.get("lanes"), dict) else {}
    return [x for n, ln in sorted(lanes.items()) for f in MESSAGE_FIELDS if (x := message_fallback(ln, n, f))]


def merge_hold_message(reason: str, commands: str) -> str:
    lead = f"{reason}. Record" if reason else "record"
    return f"{lead} the principal's answer with {commands}" if commands else ""


def task_message(ln, lane: str, tid: str, title: str) -> str:
    """The message of the commit hansa makes of a task's work: the lane's commit_message, or t0001: <title>."""
    return (_message(ln, "commit_message", tid, title, lane) or f"{tid}: {title or 'work'}")[:100]


def merge_message(ln, lane: str, tid: str, title: str) -> str:
    """The message of the merge of a task into the lane's base: the lane's merge_message, or Merge t0001: <title>."""
    return _message(ln, "merge_message", tid, title, lane) or f"Merge {tid}: {title}"


def update_message(ln, lane: str, tid: str, title: str, base: str) -> str:
    """The message of the merge of the base into a task's branch (retry --update). With a commit_message it is
    named after the task's commit, which comes after it on that branch; else Merge main into task/t0001."""
    if _message(ln, "commit_message", tid, title, lane) is None:
        return f"Merge {base} into task/{tid}"
    return f"Merge {base} into the branch of: {task_message(ln, lane, tid, title)}"


def _has_control(x: str) -> bool:
    """Whether a path has a line break or another control character."""
    return any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in x)


def account_home() -> str:
    """The home folder of the user hansa runs as, from the account (the password database), not from $HOME:
    whoever starts a hansa command sets $HOME, and a fence that followed it would stand around another
    folder than the one the logins, the settings and the programs are in."""
    try:
        import pwd
        at = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        at = ""
    return at if at and at.startswith("/") else os.path.abspath(os.path.expanduser("~"))


# The programs hansa, its server and the coordinator run outside the sandbox, besides the python hansa runs in
PROGRAMS = ("claude", "git", "srt", "node", "tmux")


CLAUDE_STANDARD = os.path.join("~", ".local", "bin", "claude")  # where Claude Code's installer puts claude


def claude_standard() -> str:
    """The standard place of claude (CLAUDE_STANDARD) for this account: the last place hansa looks for it."""
    return os.path.expanduser(CLAUDE_STANDARD)


def program_candidates(name: str, env=None) -> list:
    """Where hansa looks for a program it runs, in order: the first that can be run is the one."""
    env = os.environ if env is None else env
    found = shutil.which(name, path=env.get("PATH", os.defpath))
    if name == "claude":
        return [env.get("HANSA_CLAUDE"), found, claude_standard()]
    if adapter := adapter_program(name):
        return [env.get(adapter["program_env"]), found, os.path.join(account_home(), ".local", "bin", name)]
    if name == "tmux":
        return [env.get("HANSA_TMUX"), found, "/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"]
    return [found]


def program(name: str, env=None) -> str:
    """The program as hansa finds it, optionally in a saved environment; '' when it is not on this machine."""
    if name == "claude":
        try:
            return claude_bin(env)
        except RuntimeError:
            return ""
    return next((c for c in program_candidates(name, env) if c and os.access(c, os.X_OK)
                 and (not adapter_program(name) or os.path.isfile(c))), "")


def claude_bin(env=None) -> str:
    """The claude hansa runs: HANSA_CLAUDE's when it is set, and then no other in its place; else the first found.
    RuntimeError gives the diagnostic for commands and checks; program() returns '' for an unavailable program."""
    env = os.environ if env is None else env
    given = env.get("HANSA_CLAUDE") or ""
    if given:
        if not os.path.exists(given):
            raise RuntimeError(f"HANSA_CLAUDE is {given}, which does not exist; put Claude Code there, or set "
                               "HANSA_CLAUDE to its path (or unset it)")
        if not os.path.isfile(given) or not os.access(given, os.X_OK):
            raise RuntimeError(f"HANSA_CLAUDE is {given}, which cannot be run (not a file this account may run); "
                               "make it one, or set HANSA_CLAUDE to Claude Code's path (or unset it)")
        return given
    for c in program_candidates("claude", env):
        if c and os.access(c, os.X_OK):
            return c
    raise RuntimeError("claude was not found; install Claude Code or set HANSA_CLAUDE")


def _hops(path: str) -> list:
    """A file's full path and each path its links lead through, the last with every link resolved."""
    out = [_plain(os.path.abspath(path))]
    for _ in range(40):
        try:
            to = os.readlink(out[-1])
        except (OSError, ValueError):
            break
        out.append(_plain(os.path.join(os.path.dirname(out[-1]), to)))
    real = resolved(path)
    return out if not real or _plain(real) in out else out + [_plain(real)]


def _install(path: str) -> list:
    """The folders a program at this path is installed in, when it is in a folder of versions or packages:
    the folder that holds `versions` (~/.local/share/claude), Homebrew's Cellar with the folders beside it
    that its programs load from, the folder of npm packages (node_modules: a package and the ones it needs)."""
    names = path.split("/")
    # a framework or an app: the bundle, which holds the program and what it loads
    out = ["/".join(names[:i + 1]) for i, n in enumerate(names[:-1]) if i > 1 and n.endswith((".framework", ".app"))][:1]
    for mark in ("Cellar", "node_modules", "versions"):
        if mark in names[1:-1]:
            i = names.index(mark, 1)
            top = "/".join(names[:i]) or "/"
            if mark == "versions":
                return out + [top]
            if mark == "Cellar":
                return out + [os.path.join(top, d) for d in ("Cellar", "opt", "lib", "etc", "Frameworks")]
            return out + [os.path.join(top, mark)]
    return out


_GIT: dict = {}


def _git_exec_path(git: str) -> str:
    """Where git keeps its own programs (git --exec-path), asked once for each git; '' when it does not say."""
    key = (git, os.environ.get("GIT_EXEC_PATH"))
    if key not in _GIT:
        try:
            r = subprocess.run([git, "--exec-path"], capture_output=True, text=True, errors="replace",
                               stdin=subprocess.DEVNULL, timeout=30)
            said = r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            said = ""
        _GIT[key] = said if said.startswith("/") and "\n" not in said else ""
    return _GIT[key]


# Files and folders in the home folder that a program hansa or the coordinator runs outside the sandbox reads
# when it starts, and that can make it run a command: (what it is, the names)
HOME_STARTS = (
    ("a shell's startup file, which Claude Code takes the coordinator's shell settings from and runs",
     (".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".bash_aliases", ".profile", ".zshrc", ".zshenv",
      ".zprofile", ".zlogin", ".zlogout", ".kshrc", ".cshrc", ".tcshrc", ".login", ".config/fish", ".oh-my-zsh")),
    ("git's settings, where a hook or a monitor is a command git runs outside the sandbox",
     (".gitconfig", ".config/git")),
    ("tmux's settings, which run commands where the coordinator's tmux starts",
     (".tmux.conf", ".tmux", ".config/tmux")),
    ("Claude Code's own files (its versions, or what it keeps between runs), which run outside the sandbox",
     (".local/share/claude", ".local/state/claude", ".cache/claude", ".cache/claude-cli-nodejs",
      "Library/Caches/claude-cli-nodejs")),
    ("a folder node loads packages from, outside the sandbox too", (".node_modules", ".node_libraries", "node_modules")),
    ("srt's settings, which say what its sandbox lets through", (".srt-settings.json",)),
    ("hansa's own files in the home folder", (".hansa",)),
)
# The system's folders of settings, libraries and programs' own programs: every program reads them when it starts
SYSTEM_STARTS = ("/etc", "/lib", "/lib64", "/usr/lib", "/usr/lib64", "/usr/libexec", "/usr/local/lib")
MAC_STARTS = ("/Library/LaunchAgents", "/Library/LaunchDaemons", "/Library/Application Support/ClaudeCode")


def _text(x) -> str:
    return x if isinstance(x, str) else ""


def _run_fence(homes: list, lane_env=None) -> list:
    """What runs outside the sandbox, which no lane's write list may open: a worker that could write there
    would change what hansa, its server or the coordinator runs later, with their reach. The programs, each
    found as hansa finds it (the PATH hansa runs with, links resolved), the folder each is installed in, and
    the files each reads when it starts that can make it run a command. lane_env: the lane's env, whose
    values are read as hansa's own environment is."""
    out, beside, up = [], [], _chain(homes[0])

    def fence(f, why, to=out):  # the file or folder, all inside it and each folder above it
        f = _plain(f)
        to = beside if f.endswith((".framework", ".app")) else to  # a bundle: after what is named inside it
        wide = len(f.split("/")) < 3 or any(_seen(v) in up for v in _forms(f))  # at the top, or the home folder
        to.append((f, _above if wide else _overlaps, f"it would open {f}, {why}"))

    def installed(name, at):
        hops = _hops(at)
        for hop in hops:  # the folders first: a link is also the file it leads to, and the refusal names the folder
            for d in _install(hop):
                fence(d, f"where {name} is installed, which runs outside the sandbox")
            folder = os.path.dirname(hop)
            if os.path.basename(folder) in ("bin", "sbin"):
                for d in ("lib", "lib64", "libexec"):
                    fence(os.path.join(os.path.dirname(folder), d),
                          f"which holds what {name} loads when it starts, outside the sandbox", beside)
        for hop in reversed(hops):
            fence(hop, f"the program {name}, which runs outside the sandbox")

    for name in PROGRAMS:
        at = program(name)
        if at:
            installed(name, at)
    git = program("git")
    own = _git_exec_path(git) if git else ""
    if own:
        fence(own, "git's own programs, which run outside the sandbox")
        top = os.path.dirname(os.path.dirname(own))
        if own.endswith("/libexec/git-core") and top != "/":
            fence(os.path.join(top, "etc", "gitconfig"), "the settings git reads for the whole system, where a "
                                                         "hook or a monitor is a command git runs")
            fence(os.path.join(top, "share", "git-core"), "git's templates and settings, which hold hooks git runs")
    # the python hansa runs in
    if sys.executable:
        installed("python", sys.executable)
        for d in (os.path.dirname(sys.executable), os.path.dirname(os.path.dirname(sys.executable))):
            fence(os.path.join(d, "pyvenv.cfg"), "which says where the python that runs hansa loads its library from")
    for d in {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}:
        if d.startswith("/"):  # the prefix and above; what it holds is named below (other tools may share it)
            for f in _install(os.path.join(_plain(resolved(d) or d), "bin", "python")):  # unless it is a bundle
                fence(f, "where the python that runs hansa is installed")
            out.append((_plain(d), _above, f"it would open {_plain(d)}, the prefix of the python that runs hansa"))
            for sub in ("bin", "lib", "lib64", "libexec", "pyvenv.cfg"):
                fence(os.path.join(d, sub), "part of the python that runs hansa", beside)
    fence(os.path.dirname(os.path.abspath(__file__)), "hansa's own code")
    # the folder that holds the package, whole: bin/hansa is there, which the coordinator runs
    fence(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "the folder hansa is installed in (its "
          "code and bin/hansa, which the coordinator runs outside the sandbox)")
    version = f"{sys.version_info[0]}.{sys.version_info[1]}"
    mods = [x for x in sys.path if x]
    mods += [sysconfig.get_paths().get(k) for k in ("stdlib", "platstdlib", "purelib", "platlib")]
    try:
        mods += [*site.getsitepackages(), site.getusersitepackages()]
    except (AttributeError, OSError, TypeError):  # a python started without its site module
        pass
    for home in homes:
        mods += [os.path.join(home, ".local", "lib", f"python{version}", "site-packages"),
                 os.path.join(home, "Library", "Python", version, "lib", "python", "site-packages")]
    for d in dict.fromkeys(os.path.abspath(x) for x in mods if isinstance(x, str) and x.startswith("/")):
        fence(d, "which the python that runs hansa loads modules from (a site-packages folder's .pth file runs "
                 "in every python that starts)")
    # what the programs read when they start
    for home in homes:
        for why, names in HOME_STARTS:
            for n in names:
                fence(os.path.join(home, n), why)
        if sys.platform == "darwin":
            fence(os.path.join(home, "lib"), "where macOS looks for a library a program did not find, outside the sandbox too")
    for env in (os.environ.get, *([lane_env.get] if isinstance(lane_env, dict) else [])):
        for var, names, why in (("XDG_CONFIG_HOME", ("git",), HOME_STARTS[1][0]), ("XDG_CONFIG_HOME", ("tmux",), HOME_STARTS[2][0]),
                                ("XDG_CONFIG_HOME", ("fish",), HOME_STARTS[0][0]),
                                ("XDG_CACHE_HOME", ("claude", "claude-cli-nodejs"), HOME_STARTS[3][0]),
                                ("XDG_DATA_HOME", ("claude",), HOME_STARTS[3][0]), ("XDG_STATE_HOME", ("claude",), HOME_STARTS[3][0]),
                                ("ZDOTDIR", (".zshenv", ".zshrc", ".zprofile", ".zlogin", ".zlogout"), HOME_STARTS[0][0])):
            if _text(env(var)).startswith("/"):
                for n in names:
                    fence(os.path.join(env(var), n), why)
        for var, why in (("ENV", HOME_STARTS[0][0]), ("BASH_ENV", HOME_STARTS[0][0]),
                         ("GIT_CONFIG_GLOBAL", HOME_STARTS[1][0]), ("GIT_CONFIG_SYSTEM", HOME_STARTS[1][0])):
            if _text(env(var)).startswith("/"):
                fence(env(var), why)
        for var, why in (("NODE_PATH", "a folder node loads packages from, outside the sandbox too"),
                         ("LD_LIBRARY_PATH", "a folder programs load libraries from, outside the sandbox too"),
                         ("DYLD_LIBRARY_PATH", "a folder programs load libraries from, outside the sandbox too"),
                         ("DYLD_FALLBACK_LIBRARY_PATH", "a folder programs load libraries from, outside the sandbox too")):
            for d in _text(env(var)).split(os.pathsep):
                if d.startswith("/"):
                    fence(d, why)
    for d in SYSTEM_STARTS + (MAC_STARTS if sys.platform == "darwin" else ()):
        out.append((d, _overlaps, f"it would open {d}, the system's own settings, libraries or programs, which "
                                  f"every program reads when it starts, outside the sandbox too ({ELSEWHERE})"))
    return out + beside  # a folder beside a program last: what is named for what it holds says more


# Inside the home folder a lane's write list may hold only plain folders: no name between the home folder and
# the entry starts with a dot, and none is inside ~/Library or ~/Applications. The rest of the home folder is
# closed as a class, not by name: a shell's startup file can read any file there, so no list of the names that
# run outside the sandbox would be complete. A user's caches are closed with it (~/.cache, ~/Library/Caches,
# ~/.m2/repository, ~/.npm/_cacache and the rest): they are shared with what runs outside the sandbox (an
# app's updater, corepack's node, what brew installs from, the user's own builds), so what a worker writes
# there reaches it. A lane gets a cache folder of its own instead.
HOME_APPS = ("Library", "Applications")
# Plain names in the home folder that are a tool's own: what is there is shared with what runs outside the
# sandbox (the user's own builds, a shell that starts conda). These are the common ones, not a complete list:
# hansa cannot see what the user's shell, git or tools name in a plain folder.
TOOL_HOMES = {"go": "Go's default GOPATH, whose pkg/mod is the module cache the user's own builds share",
              "miniconda3": "a conda install, whose programs the user's shell runs",
              "anaconda3": "a conda install, whose programs the user's shell runs",
              "miniforge3": "a conda install, whose programs the user's shell runs",
              "mambaforge": "a conda install, whose programs the user's shell runs",
              "miniconda": "a conda install, whose programs the user's shell runs",
              "anaconda": "a conda install, whose programs the user's shell runs",
              "micromamba": "a conda install, whose programs the user's shell runs",
              "sdk": "where Go keeps the Go versions it downloads, which the user's own builds run"}
# On macOS even a missing name under /home calls the automounter. Leave Linuxbrew out of both fixed lists.
LINUXBREW = () if sys.platform == "darwin" else ("/home/linuxbrew/.linuxbrew",)
# Outside it, the places programs are installed, whole: what is there runs outside the sandbox sooner or later
INSTALL_TOPS = ("/opt/homebrew", *LINUXBREW, "/opt/local", "/opt/X11", "/usr", "/Applications",
                "/Library", "/nix", "/snap", "/var/lib")


def _home_closed(path: str, home: str) -> bool:
    """Whether a full path, as given or where its link leads, is inside the home folder and not a plain folder
    there."""
    homes = {_seen(w) for w in _forms(home)}
    apps = {_seen(os.path.join(w, n)) for w in _forms(home) for n in HOME_APPS}
    for v in _forms(path):
        ups = _ups(v)
        seen = [_seen(u) for u in ups]
        i = next((i for i, x in enumerate(seen) if x in homes), 0)
        if not i:  # outside the home folder, or the home folder itself (its own fence)
            continue
        names = ups[0][len(ups[i].rstrip("/")):].strip("/").split("/")
        if any(n.startswith(".") for n in names) or apps & set(seen[:i]):
            return True
    return False


def home_rule() -> str:
    """What a lane's write list may hold inside the home folder, in words."""
    return ("plain folders (no name below the home folder starts with a dot, and not inside ~/Library or "
            "~/Applications), such as ~/work/cache: a user's caches (~/.cache, ~/Library/Caches, ~/.m2/repository, "
            "~/.npm and the like) are shared with what runs outside the sandbox")


def _on_path(path: str, folder: str) -> bool:
    """Whether a full path is a folder on the PATH, above it, or inside it: a program put there is one hansa
    may run outside the sandbox. A PATH that names / closes only / (the fences for the rest stand)."""
    return _above(path, folder) or (folder != "/" and _above(folder, path))


def brew_prefixes() -> list:
    """Where Homebrew keeps what it installs, when it is on this machine: what `brew --prefix` gives, read
    from where brew is on the PATH hansa runs with (brew is <prefix>/bin/brew, or a link to
    <prefix>/Homebrew/bin/brew)."""
    out = [os.environ.get("HOMEBREW_PREFIX") or ""]
    brew = shutil.which("brew")
    for hop in _hops(brew) if brew else []:
        top = os.path.dirname(os.path.dirname(hop))
        out.append(top)
        if os.path.basename(top) == "Homebrew":  # the repository inside the prefix
            out.append(os.path.dirname(top))
    return [d for d in dict.fromkeys(_plain(d) for d in out if d.startswith("/")) if len(d.split("/")) > 2]


def _install_fence(home: str) -> list:
    """The places programs are installed, outside the home folder: none may be listed, nor a folder inside or
    above one. A home folder that is itself inside one (an account of the system's, under /var/lib) keeps its
    own rule."""
    homes = {_seen(w) for w in _forms(home)}

    def hit(path, top):
        return any(_overlaps(v, top) and not homes & {_seen(u) for u in _ups(v)[1:]} for v in _forms(path))

    why = f"where programs are installed: what is there runs outside the sandbox ({ELSEWHERE})"
    return [(d, hit, f"it would open {d}, {why}") for d in dict.fromkeys([*brew_prefixes(), *INSTALL_TOPS])]


def _breaks(path: str) -> bool:
    """Whether a name in a full path, as given or where its link leads, has a pattern character, or one that
    turns into one when the name is normalized (NFKC: the look-alike backslashes U+FF3C and U+FE68, the wide
    brackets and stars)."""
    return any(c in w for v in _forms(path) for w in (v, unicodedata.normalize("NFKC", v)) for c in RULE_BREAKERS)


BREAKS_WHY = f"a name in it (or where its link leads) has one of {RULE_BREAKERS} or a look-alike of one"


def _repo_fences(lanes, contents=False) -> list:
    """The lanes' repositories, as fences: no hide entry may be one or above one (runs read them), and no write
    entry may be one, inside one or above one (contents): hansa runs git there outside the sandbox, so a hook or
    a git setting a worker put there would run outside it."""
    relation = "inside or above" if contents else "above"
    return [(repo, _overlaps if contents else _above,
             f"it is {repo}, lane {name}'s repository, or a folder {relation} it")
            for name, repo in lane_repos({"lanes": lanes}) if repo.startswith("/")]


@_one_look
def write_problems(paths, repo=None, root=None, providers=None, denied=(), env=None, others=None, lanes=None) -> list:
    """What is wrong with a lane's write list: the folders its workers may write besides the worktree.
    None may open what the sandbox otherwise keeps closed, or what hansa runs from outside it. denied: what
    the principal keeps workers from reading (deny_split's good ones). env: the lane's env, which reaches
    the lane's commands in the sandbox: what it names is closed as what hansa's own environment names is, so
    workers cannot write where a lane's commands look. others: the env of each other lane on the desk
    (other_envs), whose PATH folders and named paths are closed the same way. lanes: all lanes on this desk,
    whose repositories, contents and parents no write entry may open."""
    if not isinstance(paths, list) or len(paths) > MAX_WRITE or \
            not all(isinstance(x, str) and x.startswith("/") and "\0" not in x and len(x) <= 1000 for x in paths):
        return [f"write must be a list of up to {MAX_WRITE} full paths starting with /, such as "
                "/Users/me/hansa-cache/shop-desk/a/pip, shop-desk the last two folders joined by -"]
    if not paths:
        return []
    homes = run_homes()
    fenced = []
    for home in homes:
        fenced.append((home, _above, f"it would open {home}, the home folder of the user hansa runs as"))
        fenced += _mac_fence(home)
    if root:
        fenced.append((str(root), _overlaps, "it is the desk's, which holds the keys and hansa's state"))
        fenced += [(d, _overlaps, f"it is in or above {d}, another desk on this account's list (hansa up), which "
                                  "holds that desk's keys and state") for d in other_desks(root)]
        fenced.append((str(desks_file()), _above, "it would open the account's list of desks, which hansa up runs"))
        fenced.append((str(account_web_token_file()), _above, "it would open the account's page key"))
        from .prices import prices_file
        for path in dict.fromkeys([prices_file(), prices_file(Desk(root))]):
            fenced.append((str(path), _above, "it would open the account's prices"))
            fenced.append((str(path.with_suffix(".lock")), _above, "it would open the account's prices lock"))
    if isinstance(repo, str) and repo.startswith("/"):
        fenced.append((os.path.join(repo, ".git"), lambda a, b: _above(b, a),  # around it: the repository's
                       "it is the repository's .git folder, whose history hansa keeps"))
        fenced.append((repo, _overlaps, f"it would open {repo}, the lane's repository; workers change code "
                                        "only in their worktree"))
    fenced += _repo_fences(lanes, contents=True)
    for d, _ in listed_desks() if root else []:
        if _above(str(d), str(root)) and _above(str(root), str(d)):
            continue
        settings_path = d / "settings.json"
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            if not isinstance(settings, dict):
                raise ValueError
        except (OSError, ValueError):
            return [f"write cannot include {x}: cannot check lane repositories for desk {d}; make "
                    f"{settings_path} readable as a UTF-8 JSON object" for x in paths]
        fenced += [(r, hit, f"{why} (desk {d})")
                   for r, hit, why in _repo_fences(settings.get("lanes"), contents=True)]
    for name, pv in (providers if isinstance(providers, dict) else {}).items():
        if kind := adapter_kind(pv):
            h = pv.get(kind["home_field"])
            if isinstance(h, str) and h.startswith("/"):
                fenced.append((h, _overlaps, f"it would open {h}, provider {name}'s {kind['home_label']}, "
                                             "which workers may not read"))
            continue
        if isinstance(pv, dict) and isinstance(pv.get("config_dir", ""), str) \
                and (root or pv.get("kind") == "subscription"):
            h = str(claude_home(Path(root or "/") / ".hansa", name, pv))
            if h.startswith("/"):  # a relative config_dir is refused above
                fenced.append((h, _overlaps, f"it would open {h}, provider {name}'s Claude Code folder, "
                                             "which workers may not read"))
    for home in homes:
        mine = os.path.join(home, ".claude")  # whichever folder the providers use: its settings and hooks
        fenced.append((mine, _overlaps, f"it would open {mine}, the machine owner's Claude Code folder"))
        fenced += [(os.path.join(home, f), _overlaps, f"it would open {os.path.join(home, f)}, a login or key "
                                                      "that workers may not read") for f in home_secrets(shell_startup=False)]
    fenced += [(d, _overlaps, f"it would open {d}, which the principal keeps workers from reading") for d in denied]
    fenced += _top_fence()
    on_path = [_plain(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d.startswith("/")]
    fenced += [(d, _above, f"it would open {d}, a folder on the PATH hansa runs with") for d in on_path]
    env = {k: v for k, v in env.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(env, dict) else {}
    others = {n: {k: v for k, v in e.items() if isinstance(k, str) and isinstance(v, str)}
              for n, e in (others.items() if isinstance(others, dict) else ()) if isinstance(e, dict)}
    envs = [("the lane's", env), *((f"lane {n}'s", e) for n, e in others.items())]
    fenced += [(_plain(d), _on_path, f"it would open {_plain(d)}, a folder on {whose} PATH (its env), is inside it "
                                     "or above it: a lane's commands find their programs there, so a program a "
                                     "worker put there would run in their place (put a tool's bin folder on the "
                                     "PATH inside the check or setup command instead)")
               for whose, e in envs for d in e.get("PATH", "").split(os.pathsep) if d.startswith("/")]
    fenced += _run_fence(homes, env)
    # after the programs hansa knows, which say more: whatever else is in a PATH folder, there or not yet
    fenced += [(d, _on_path, f"it is inside {d}, a folder on the PATH hansa runs with: a program there runs "
                             f"outside the sandbox ({ELSEWHERE})") for d in on_path]
    fenced += _install_fence(homes[0])
    # every path the lane's env names, but those of the variables that point a tool at the lane's own folder
    fenced += [(d, _on_path, f"it would open {d}, which {whose} env names in {k} (or it is inside it): what a "
                             "lane's env names is where the lane's commands look, so it is closed to workers "
                             f"(but a cache variable such as {CACHE_ENV[2]}, {CACHE_ENV[0]} or UV_CACHE_DIR, which "
                             "may point at the lane's own folder; set the other inside the check or setup command)")
               for whose, e in envs for k, v in e.items() if k != "PATH" and k not in CACHE_ENV and k not in XDG_OPEN
               for d in env_paths(v, homes[0])]
    for home in homes:
        fenced += [(os.path.join(home, n), _overlaps, f"it would open {os.path.join(home, n)}, {what}; {OWN_FOLDER}")
                   for n, what in TOOL_HOMES.items()]
        fenced.append((home, _home_closed, f"it is inside {home}, the home folder, where a write list may hold only "
                                           f"{home_rule()}; {OWN_FOLDER}"))
    p = []
    for x in paths:
        if _has_control(x):  # a line break would split one entry into two where it is written
            p.append(f"write cannot include {json.dumps(x)}: it has a line break or another control character")
            continue
        if _has_format(x):
            p.append(f"write cannot include {json.dumps(x)}: {FORMAT_WHY}")
            continue
        for f, hit, why in fenced:
            if hit(x, f):  # as the disk sees both: as given and with links resolved, in any case it ignores
                p.append(f"write cannot include {x}: {_as_written(x, f, why)}")
                break
        else:
            if unresolved_why(x):  # what it opens cannot be checked
                p.append(f"write cannot include {x}: {unresolved_why(x)}")
            elif _breaks(x):  # the sandbox may read it as a pattern
                p.append(f"write cannot include {x}: {BREAKS_WHY}, which the sandbox may read as a pattern and "
                         "open more than the one folder")
    return p


DENY_LIST_WHY = (f"what workers may not read must be a list of up to {MAX_DENY} full paths, one per line")
DENY_AT = "workers cannot be kept from reading "
# Folders no entry of workers_may_not_read may be or be above (deny_split): the system's programs and libraries,
# which every command runs on. What is below them may be listed.
SYSTEM_FOLDERS = SYSTEM_STARTS + ("/bin", "/sbin", "/lib32", "/libx32", "/usr/bin", "/usr/sbin", "/usr/lib32",
                                  "/usr/local/bin", "/usr/share", "/proc", "/nix/store", "/opt/homebrew/bin",
                                  "/opt/homebrew/lib", "/System/Library", "/Library/Developer/CommandLineTools")
# the folders Homebrew's program links (bin, opt) lead into: a single formula's folder in them may be listed
BREW_FOLDERS = tuple(f"{top}/{d}" for top in ("/opt/homebrew", "/usr/local", *LINUXBREW)
                     for d in ("Cellar", "opt", "Caskroom"))
# and the folders in the home folder where tools keep their settings and caches (~/Library too, on macOS)
HOME_TOOL_FOLDERS = (".config", ".local", ".cache")


def deny_split(paths, root=None, lanes=None) -> tuple:
    """deny_parts without telling apart the entries that stop runs: (those kept, a line for each of the others)."""
    return deny_parts(paths, root, lanes)[:2]


@_one_look
def deny_parts(paths, root=None, lanes=None, for_lanes=None) -> tuple:
    """The folders and files the principal keeps workers from reading: (those that are kept from them, what is
    wrong with the others, one line each, the lines of those among them that stop every run). None may close
    what a worker needs in order to run: the home folder or a folder above it, the desk or above it, a lane's
    repository or above it, a folder on the PATH or above it. Each is compared as the disk sees it (_above).
    One that does not exist yet is accepted, and so is one whose links cannot be followed (unresolved_why): it
    is denied as given, in every form hansa can work out. Left out of a run, rather than stopping it, is only an
    entry that would close a lane's repository, a worktree or a folder on the PATH, and nothing else: a
    contradiction the coordinator and the principal settle (a lane may be added, a worktree made, the PATH differ
    from where the page was saved). Any other that does not hold now (a pattern character in a name or where a
    link leads, say) was closed by the principal and cannot be applied: no run starts until it is changed.
    `for_lanes`, a list: given the lines of those left out for a lane's repository or worktree (the others are
    left out only for a folder on the PATH)."""
    if not isinstance(paths, list) or len(paths) > MAX_DENY:
        return [], [DENY_LIST_WHY], [DENY_LIST_WHY]
    home = account_home()
    fenced = [("/", _above, "it is the whole machine"),
              (home, _above, f"it is {home}, the home folder of the user hansa runs as, or a folder above it")]
    if sys.platform == "darwin":
        fenced.append((DATA, _above, f"it is {DATA}, the volume macOS keeps everything on, or a folder above it"))
    if root:
        fenced.append((str(root), _above, f"it is {root}, the desk, or a folder above it"))
    # Setups and checks run our relay inside srt, before the lane's env.
    # These are hard refusals even when also on the PATH or above a lane's repository.
    code = os.path.dirname(os.path.abspath(__file__))
    for p in (code, os.path.join(code, "srt_output.py")):
        fenced.append((p, _above, f"it hides {p}, hansa's output relay: setups and checks need to read it"))
    repos = _repo_fences(lanes)
    fenced += repos
    settled = {why for _, _, why in repos}  # left out of runs rather than stopping them
    # said along with any other reason, as which folders are on the PATH differs from machine to machine
    path_fenced = [(d, _above, f"it is {d}, a folder on the PATH hansa runs with, or a folder above it: workers "
                                "could not run their tools")
                   for d in os.environ.get("PATH", "").split(os.pathsep) if d.startswith("/")]
    fenced += [(d, _above, f"it is {d}, where the system keeps its programs and libraries, or a folder above it: "
                           "workers could not run their tools") for d in SYSTEM_FOLDERS]
    fenced += [(d, _above, f"it is {d}, where Homebrew's programs are, or a folder above it: workers could not run "
                           "their tools") for d in BREW_FOLDERS]
    fenced.append(("/dev", _overlaps, "it is /dev or inside it, the system's devices: workers' commands need /dev/null, "
                                      "/dev/tty and /dev/urandom"))
    # these leave what is inside them open to listing, so a folder on the PATH inside them is said as well
    in_parts = [(os.path.join(home, d), _above, f"it is {os.path.join(home, d)}, where tools keep their settings and "
                 "caches in the home folder, or a folder above it: name the files in it instead")
                for d in HOME_TOOL_FOLDERS + (("Library",) if sys.platform == "darwin" else ())]
    fenced += in_parts
    fenced += [(d, _above, f"it is {d}, the temporary folder, or a folder above it: workers' commands and tools "
                           "write and read there") for d in dict.fromkeys(("/tmp", "/var/tmp", tempfile.gettempdir()))]
    if root:
        wts = Path(root) / "worktrees"
        own = {wts / x for x in (lanes if isinstance(lanes, dict) else {})}
        own |= set(wts.iterdir()) if wts.is_dir() else set()
        fenced += [(str(d), _above, f"it is {d}, the desk's worktrees folder or a lane's worktree in it, or a folder "
                                    "above it: workers work there") for d in [wts, *sorted(own)]]
        settled |= {f[2] for f in fenced[-1 - len(own):]}
    good, p, stops, seen = [], [], [], set()
    for x in paths:
        if not isinstance(x, str) or not x.startswith("/") or _has_control(x) or len(x) > 1000:
            p.append(f"{DENY_AT}{x if isinstance(x, str) and not _has_control(x) else json.dumps(x)}: it must be a "
                     "full path starting with /, such as /Users/me/.config/myproject/keys, with no line break or "
                     "other control character")
            stops.append(p[-1])
            continue
        if _has_format(x):
            p.append(f"{DENY_AT}{json.dumps(x)}: {FORMAT_WHY}")
            stops.append(p[-1])
            continue
        # one whose links cannot be followed is kept, denied as given: refused, it would be read
        hits = [(f, why) for f, hit, why in fenced if hit(x, f)]
        paths_in = [(d, why) for d, hit, why in path_fenced if hit(x, d)]
        # the reason said is one that covers every folder on the PATH the entry holds (/, the home folder, /usr/bin
        # for /usr), which is then not said; else the first, and the folder on the PATH with it
        said = next(((f, why) for f, why in hits if paths_in and all(_above(f, d) for d, _ in paths_in)
                     and why not in (w for _, _, w in in_parts)), None)
        on_path = "" if said else next((why for _, why in paths_in), "")
        said = said or next(iter(hits), None)
        why = "; and ".join(w for w in (said[1] if said else "", on_path) if w)
        breaks = _breaks(x)  # said first: it is what keeps the entry from being written, whatever else it would close
        if breaks:
            why = "; and ".join(w for w in (f"{BREAKS_WHY}, which the sandbox and a permission rule may read as a "
                                            "pattern", why) if w)
        if why:
            p.append(f"{DENY_AT}{x}: {why}")
            if breaks or any(w not in settled for _, w in hits):
                stops.append(p[-1])
            elif hits and for_lanes is not None:  # left out for a lane's repository or worktree, not the PATH alone
                for_lanes.append(p[-1])
        elif _seen(x) not in seen:  # one path once, however it is spelled
            seen.add(_seen(x))
            good.append(stored(x))
    return good, p, stops


def page_list_problems(new: dict, on_disk: dict, root=None) -> list:
    """What a page save refuses first, of what workers may not read."""
    changed = new.get("workers_may_not_read", []) != on_disk.get("workers_may_not_read")
    if isinstance(new.get("workers_may_not_read", []), list):
        _, bad = deny_split(new.get("workers_may_not_read", []), root, new.get("lanes"))
        if bad and changed:  # each must hold now; one that went bad later does not keep the rest from saving
            return bad
    return []


def hidden_by(s: dict) -> dict:
    """Who added each entry of what workers may not read that the coordinator added (HIDDEN_BY): {entry: {by, at}}."""
    by = s.get(HIDDEN_BY)
    return {x: v for x, v in by.items() if isinstance(v, dict)} if isinstance(by, dict) else {}


def hidden_note(s: dict, entry: str) -> str:
    """Beside an entry of what workers may not read, in hansa explain: who added it, when the coordinator did."""
    v = hidden_by(s).get(entry)
    if not v:
        return ""
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(v["at"])) if isinstance(v.get("at"), (int, float)) else "?"
    return f" (added by the {v.get('by') or 'coordinator'} with hansa hide, {at})"


def no_read_unusable(s: dict, root=None) -> list:
    """The entries of what workers may not read that are not applied, a line each in hansa explain's words, with
    who added it beside one the coordinator added."""
    def noted(line):
        x = line.removeprefix(DENY_AT)
        e = max((e for e in hidden_by(s) if x.startswith(e + ": ")), key=len, default=None)
        return e + hidden_note(s, e) + x[len(e):] if e else x
    _, left, stops = no_read_parts(s, root)
    return [f"not applied, and no run starts: {noted(x)}" for x in stops] + [f"not applied: {noted(x)}" for x in left]


def kept_from_workers(s: dict, root=None) -> tuple:
    """deny_split for a desk's settings: (what the principal keeps workers from reading, a line for each entry
    of the list that is not applied)."""
    return deny_split(s.get("workers_may_not_read", []), root, s.get("lanes"))


def no_read_parts(s: dict, root=None) -> tuple:
    """deny_parts for a desk's settings: (what the principal keeps workers from reading, a line for each entry
    left out of runs, a line for each entry that stops them)."""
    lane_held = []
    good, said, stops = deny_parts(s.get("workers_may_not_read", []), root, s.get("lanes"), lane_held)
    return good, [x + (LEFT_OUT_NOTE if x in lane_held else PATH_LEFT_OUT_NOTE) for x in said if x not in stops], stops


NO_READ_KEEP = 60  # seconds a look of no_read_parts_shown serves the page and hansa status
_NO_READ_SEEN: dict = {}


def no_read_parts_shown(s: dict, root=None) -> tuple:
    """no_read_parts for what is only shown (hansa status, the page's polls and its Settings): the same look is
    used again for NO_READ_KEEP seconds while the list, the lanes, the PATH and the desk's worktrees are what they
    were. Each run checks the list itself as it starts (run_sandbox.py), so nothing rests on this copy."""
    wts = Path(root) / "worktrees" if root else None
    try:
        names = sorted(os.listdir(wts)) if wts else []
    except OSError:
        names = None
    key = json.dumps([str(root), s.get("workers_may_not_read", []), s.get("lanes"), os.environ.get("PATH", ""),
                      names, account_home(), tempfile.gettempdir(), sys.platform], sort_keys=True, default=str)
    seen = _NO_READ_SEEN.get(str(root))
    if not seen or seen[0] != key or time.monotonic() - seen[1] >= NO_READ_KEEP:
        seen = _NO_READ_SEEN[str(root)] = (key, time.monotonic(), no_read_parts(s, root))
    return tuple(list(x) for x in seen[2])


LEFT_OUT_NOTE = ("; left out of every run, so that folder is open to the runs of that lane and every other (workers, "
                 "verifiers, setups, checks, the coordinator) until the principal and the coordinator "
                 "settle it")
# for one left out only as it covers a folder on the PATH: no lane is nearer to it than another
PATH_LEFT_OUT_NOTE = ("; left out of every run, so that folder is open to every run (workers, verifiers, setups, "
                      "checks, the coordinator) until the principal and the coordinator settle it")


NO_READ_STOP = ("hansa starts no worker, verifier or coordinator while an entry of what workers may "
                "not read cannot be applied, as that folder would be open to them: {lines}. The principal changes "
                "or removes it on the web page, Settings")


def no_read_stop(s: dict, root=None) -> str:
    """'' when every entry of what workers may not read can be applied or is only left out (no_read_parts);
    otherwise what to say when hansa refuses to start a run, naming each entry and why."""
    return stop_text(no_read_parts(s, root)[2])


def stop_text(stops: list) -> str:
    """What hansa says when it refuses to start a run for these entries of what workers may not read."""
    return NO_READ_STOP.format(lines="; ".join(x.removeprefix(DENY_AT) for x in stops)) if stops else ""
# Claude Code's own tools that reach the network from its own process, outside the sandbox's network list:
# WebFetch only as WebFetch(domain:HOST), WebSearch as it is. The MCP tools reach servers that run outside the
# sandbox too, and no rule holds them to listed sites: no lane lists them.
MCP_TOOLS = ("ListMcpResourcesTool", "ReadMcpResourceTool")
WEB_FETCH_HOW = ("list each site as WebFetch(domain:HOST), with HOST a public site's name as the network list writes "
                 "it, such as WebFetch(domain:docs.python.org) or WebFetch(domain:*.python.org)")
# Names meant for this machine or a local or private network: WebFetch, outside the sandbox, would reach them
LOCAL_SUFFIXES = ("localhost", "local", "internal", "lan", "home.arpa", "arpa", "test", "invalid", "example",
                  "localdomain")
# Well-known names that come back as an address written in them (127.0.0.1.nip.io) or as this machine (lvh.me),
# with every name under them
LOOPBACK_NAMES = ("nip.io", "sslip.io", "xip.io", "traefik.me", "localtest.me", "lvh.me", "vcap.me", "lacolhost.com")
# Common suffixes under which every name belongs to someone else: a wildcard over one opens all of them
SHARED_SUFFIXES = frozenset((
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "com.au", "net.au", "org.au", "co.jp", "ne.jp", "or.jp",
    "com.cn", "net.cn", "org.cn", "com.hk", "com.tw", "com.sg", "co.kr", "co.nz", "co.in", "co.za", "com.br",
    "com.mx", "com.ar", "com.tr", "co.il", "co.id", "com.my", "com.ph", "com.vn", "com.ru",
    "github.io", "gitlab.io", "pages.dev", "workers.dev", "vercel.app", "netlify.app", "herokuapp.com",
    "appspot.com", "web.app", "firebaseapp.com", "blogspot.com", "cloudfront.net", "amazonaws.com",
    "azurewebsites.net", "ngrok.io", "ngrok-free.app", "onrender.com", "fly.dev", "glitch.me", "repl.co",
    "s3.amazonaws.com", "r2.dev", "surge.sh", "readthedocs.io"))


def split_rules(text: str) -> list:
    """The rules Claude Code reads out of one value of --allowedTools or --disallowedTools, split as it splits
    them: on commas and spaces outside parentheses, where being inside is an on/off flag that every ( turns on and
    every ) turns off, not a depth. So Bash(echo $(true) WebFetch ok) reaches it as Bash(echo $(true), WebFetch
    and ok); Bash(echo $(date):*) and Read(//x/Application Support/**) as themselves."""
    out, cur, inside = [], "", False
    for c in text:
        if c in "()":
            inside, cur = c == "(", cur + c
        elif c in ", " and inside:
            cur += c
        elif c == ",":
            out, cur = out + [cur.strip()] if cur.strip() else out, ""
        elif c == " ":
            if cur.strip():
                out, cur = out + [cur.strip()], ""
        elif cur or c.strip():
            cur += c
    if cur.strip():
        out.append(cur.strip())
    return out


def one_rule(rule) -> bool:
    """Whether a rule reaches Claude Code as itself and nothing else (split_rules): a tool name, then at most one
    parenthesised part that closes at the rule's last character, and no control characters."""
    if not isinstance(rule, str) or _has_control(rule):
        return False
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", rule)
    rest = rule[m.end():] if m else None
    if rest is None or rest and (len(rest) < 3 or rest[0] != "(" or rest[-1] != ")"):
        return False
    return split_rules(rule) == [rule]


def path_rule_problem(path) -> str:
    """Why a folder cannot be closed or opened to Claude Code's tools by a rule hansa writes for it
    (Read(//PATH/**), Read(//PATH)): the rule would reach Claude Code as several (split_rules), and a deny rule
    split so leaves the folder open; '' for a path that makes one rule. Such a path must move: hansa never drops
    the rule and runs on."""
    p = str(path)
    if all(one_rule(f"Read(//{p.lstrip('/')}{end})") for end in ("", "/**")):
        return ""
    return (f"the path {p} would make rules for Claude Code's tools (such as Read(//{p.lstrip('/')}/**)) that it "
            f"reads as more than one, as after a ')' it splits them on commas and spaces, so a rule closing that "
            f"folder would not close it: move it to a path with no ')' followed later by a space or a comma")


# Characters srt's denyRead and Claude Code's Read rules read as a pattern in a path, not as themselves: a rule for
# a/[1]/desk/secrets matches a/1/desk/secrets and leaves the real folder open. { } and ( ) match as themselves
# there (a ')' that would split a rule is path_rule_problem's)
PATTERN_CHARS = "[]*?\\"


def pattern_chars(path) -> str:
    """The PATTERN_CHARS a full path has, as given or where its links lead, or as a look-alike of one (the wide
    brackets, star and question mark, the look-alike backslashes); '' for none."""
    forms = [w for v in _forms(str(path)) for w in (v, unicodedata.normalize("NFKC", v))]
    return "".join(c for c in PATTERN_CHARS if any(c in w for w in forms))


def pattern_path_problem(path, what: str, closes: str) -> str:
    """Why hansa may not write rules under `path` (`what` it is, the rules that would then close nothing:
    `closes`): it has one of PATTERN_CHARS (pattern_chars); '' for a path with none. Such a path must move: hansa
    escapes nothing and starts nothing with such a rule."""
    found = pattern_chars(path)
    if not found:
        return ""
    real = resolved(str(path)) or str(path)
    at = str(path) if real == str(path) else f"{path} (where its links lead: {real})"
    return (f"{what} {at} has {' '.join(found)} in it, which the sandbox's deny list and Claude Code's Read rules "
            f"read as a pattern, not as itself, so the rules that close {closes} would match another folder and "
            f"leave it open: move it to a path with none of {' '.join(PATTERN_CHARS)}")


def desk_paths_problem(desk, homes=(), repos=()) -> str:
    """pattern_path_problem for the folders hansa writes deny rules under for every run and the coordinator: the
    desk's (as given and where its links lead), each home folder the logins list is made in, and the lanes'
    repositories (`repos`: (lane, path)); '' for none."""
    for x in dict.fromkeys([str(desk.given), str(desk.root)]):  # as given first: it says where its links lead
        why = pattern_path_problem(x, "the desk", "its secrets/, .hansa/, notes/ and CLAUDE.md")
        if why:
            return why
    for h in dict.fromkeys(str(h) for h in homes if h):
        why = pattern_path_problem(h, "the home folder", "the logins and keys in it that no run may read")
        if why:
            return why
    for name, r in repos:
        why = pattern_path_problem(r, f"lane {name}'s repository", "git's data in it")
        if why:
            return why
    return ""


def lane_repos(s: dict) -> list:
    """(lane, repository) for each lane of a desk's settings that names one."""
    lanes = s.get("lanes") if isinstance(s.get("lanes"), dict) else {}
    return [(n, ln["repo"]) for n, ln in lanes.items() if isinstance(ln, dict) and isinstance(ln.get("repo"), str)]


def desks_file(*, env=None) -> Path:
    """The account's list of desks: init and each server start list the desk, and hansa up starts them."""
    env = os.environ if env is None else env
    # A relative state home would let the current folder supply its own list of trusted desks.
    state = Path(env.get("XDG_STATE_HOME") or "")
    if not state.is_absolute():
        state = Path.home() / ".local" / "state"
    return state / "hansa" / "desks.json"


def server_desks_file(desk: Desk) -> Path | None:
    """The desk list in the server's recorded environment, when it runs as this account."""
    from . import account
    if account.desk_account(desk.root):  # for root on another account's desk, its own hansa reads its record
        return None
    record = desk.state_dir / "serve-start.json"
    try:
        start = read_json(record) if record.is_file() else None
    except (OSError, UnicodeError):
        return None
    env = start.get("env") if isinstance(start, dict) else None
    if isinstance(env, dict) and isinstance(env.get("XDG_STATE_HOME", ""), str):
        return desks_file(env=env)
    return None


WEB_TOKEN = re.compile(r"v2_[A-Za-z0-9_-]{43}")


def account_web_token_file(*, listed: Path | None = None) -> Path:
    return (desks_file() if listed is None else listed).with_name("account-web-token")


def _check_account_token_file(st) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file")
    if st.st_uid != _uid():
        raise OSError(errno.EACCES, "belongs to another account")


def _read_web_token(path: Path, *, close_to_others: bool = False, require_private: bool = False) -> str:
    """Read only this account's regular file, even if the path changes between checking and opening it."""
    seen = path.lstat()
    _check_account_token_file(seen)
    if close_to_others and not seen.st_mode & stat.S_IRUSR:
        os.chmod(path, 0o600)  # an owner can make the file readable before opening it
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        _check_account_token_file(st)
        if not os.path.samestat(seen, st):
            raise OSError(errno.EAGAIN, "the file changed while it was being opened")
        if require_private and st.st_mode & 0o077:
            raise OSError(errno.EACCES, "open to other accounts")
        if close_to_others and stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(f.fileno(), 0o600)
        raw = f.read(128)  # a key and incidental whitespace, without reading an arbitrarily large malformed file
    token = raw.decode("ascii", errors="replace").strip()
    return token if len(raw) < 128 and WEB_TOKEN.fullmatch(token) else ""


def account_web_token(*, command: str = "serve", listed: Path | None = None) -> str | None:
    """Return or create the account's page key under the desk-list lock, or report why it could not be used."""
    from .up import _private_lock
    listed = desks_file() if listed is None else listed
    path = account_web_token_file(listed=listed)
    try:
        mkdir_private(listed.parent)
        with _private_lock(listed) as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            try:
                token = _read_web_token(path, close_to_others=True)
            except FileNotFoundError:
                token = ""
            if not token:
                try:
                    _check_account_token_file(path.lstat())
                except FileNotFoundError:
                    pass
                token = "v2_" + _secrets.token_urlsafe(32)
                write_text(path, token, mode=0o600, follow_symlinks=False)
            return token
    except OSError as e:
        print(f"hansa {command}: the account's page key at {str(path)!r} is unavailable ({e.strerror or e}). "
              "Using this desk's page key.", file=sys.stderr, flush=True)
        return None


def _desks_entries(*, listed: Path | None = None) -> tuple:
    """(what the account's list of desks holds, '' or why it cannot be used): a missing list holds nothing; one that
    is there but cannot be read, is empty, is not JSON or not a list, or is a link that leads nowhere, holds nothing
    and says why."""
    f = desks_file() if listed is None else listed
    try:
        text = "" if f.is_symlink() and not f.exists() else f.read_text(encoding="utf-8")
        entries = json.loads(text) if text.strip() else None
        if isinstance(entries, list):
            return entries, ""
        why = ("a link that leads nowhere" if f.is_symlink() and not f.exists() else
               "empty" if not text.strip() else "not a JSON list")
    except FileNotFoundError:
        return [], ""
    except json.JSONDecodeError:
        why = "not JSON"
    except (OSError, UnicodeDecodeError) as e:
        why = e.strerror if isinstance(e, OSError) and e.strerror else type(e).__name__
    return [], (f"hansa cannot read the account's list of desks, {f} ({why}), so it cannot tell which other "
                "desks to hide from runs: no run starts until that file can be read as a JSON list (fix its "
                "permissions or what it holds, or move away what stands in its place). "
                "If you move it away, start each desk once with hansa serve by hand.")


def desks_list_problem() -> str:
    """'' when the account's list of desks can be read or is missing; else why no run starts (_desks_entries)."""
    return _desks_entries()[1]


def _has_desk_state(root: Path) -> bool:
    """A damaged desk can still hold private files. Keep it closed if we cannot tell."""
    try:
        if not stat.S_ISDIR(root.stat().st_mode):
            return False
        for name in ("secrets", ".hansa"):
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                if stat.S_ISDIR((root / name).stat().st_mode):
                    return True
        return not os.access(root, os.R_OK | os.X_OK)
    except (FileNotFoundError, NotADirectoryError, ValueError):  # including a NUL in a listed path
        return False
    except OSError:
        return True


def listed_desks(*, include_missing: bool = False, listed: Path | None = None, for_fence: bool = False) -> list:
    """The desks on the account's list, as hansa up reads it: (folder, entry) for each folder that is a desk now;
    none while the list cannot be read (desks_list_problem, which keeps runs from starting meanwhile).
    include_missing keeps every entry for the account's overview. Only fences keep incomplete desks with state."""
    entries = _desks_entries(listed=listed)[0]
    out = []
    for rec in entries if isinstance(entries, list) else []:
        if not isinstance(rec, dict) or not isinstance(rec.get("desk"), str) or not rec["desk"]:
            continue
        root = Path(rec["desk"])
        if include_missing:
            out.append((root, rec))
            continue
        with contextlib.suppress(OSError):
            if (root / "settings.json").is_file() and (root / "tasks").is_dir():
                out.append((root, rec))
                continue
        if for_fence and _has_desk_state(root):
            out.append((root, rec))
    return out


def other_desks(root, *, for_fence=True) -> list:
    """The folders of the other desks on the account's list (listed_desks), each once: none that is this desk
    (`root`), holds it or is inside it."""
    return list(dict.fromkeys(str(r) for r, _ in listed_desks(for_fence=for_fence)
                              if str(r).startswith("/") and not _overlaps(str(r), str(root))))


# The files and folders hansa keeps in a desk (the layout above), and the card
DESK_LAYOUT = ("settings.json", "secrets", "lanes", "tasks", "worktrees", "notes", "events.jsonl", "asks.json",
               "PAUSED", "statusline.json", ".hansa", "CLAUDE.md")


def holding_desks_parts(root, repos) -> list:
    """For each other desk on the account's list that holds this desk (`root`) or one of its lanes' repositories
    (`repos`), so that it is not hidden whole (other_desks, run.other_desks_hidden): its DESK_LAYOUT entries that
    hold neither, in each spelling of its path. None for a desk inside this one: this desk's own fence covers it."""
    keep, out = [str(root), *repos], []
    for d in dict.fromkeys(str(r) for r, _ in listed_desks(for_fence=True)):
        if d.startswith("/") and not _above(str(root), d) and any(_above(d, k) for k in keep):
            names = [n for n in DESK_LAYOUT if not any(_above(os.path.join(d, n), k) for k in keep)]
            out += [os.path.join(x, n) for x in path_spellings(d) for n in names]
    return list(dict.fromkeys(out))


def listed_overlaps(root) -> list:
    """The folders of the other desks on the account's list that hold this desk's folder (`root`) or are in it."""
    return list(dict.fromkeys(str(r) for r, _ in listed_desks()  # one above the other, not the same folder
                              if str(r).startswith("/") and _above(str(r), str(root)) != _above(str(root), str(r))))


def session_or_run() -> bool:
    """Whether hansa runs inside a Claude Code session (its Bash tool, a helper's, the ! prefix: the session's
    variables, hansa.session_vars) or in a run hansa started (a worker, a setup, a check: HANSA_TASK, which hansa
    gives each), and not as root's handoff to the desk's account (up.handed_from_root): where outer_desk applies."""
    from . import session_vars
    if not (session_vars() or os.environ.get("HANSA_TASK")):
        return False
    from .up import handed_from_root
    return not handed_from_root()


def outer_desk(root) -> str:
    """The folder of a desk that holds the folder `root` (any folder above it that is a desk, is_desk), nearest
    first; '' when none does. A folder in that desk's .hansa/tmp (run.RUN_TMP_DIR: where hansa makes the TMPDIR of
    each lane command on Linux, as a lane's check running hansa's own tests makes its desks there) is not held by
    it: neither a Claude Code session nor a worker writes there (cli.permissions, the runs' sandboxes hide .hansa).
    A folder on the way that cannot be looked into is passed (a sandbox may close the outer desk)."""
    here = Path(os.path.abspath(str(root)))
    here = Path(resolved(str(here)) or here)
    for d in here.parents:
        try:
            if not Desk(d).is_desk():
                continue
        except OSError:
            continue
        from .run import RUN_TMP_DIR
        if not _above(str(d / ".hansa" / RUN_TMP_DIR), str(here)):
            return str(d)
    return ""


def inner_desk_problem(root) -> str:
    """Why hansa does not take the folder `root` as a desk (to use or to make) here: in a Claude Code session or a
    run hansa started (session_or_run), a folder inside another desk (outer_desk: its notes/, worktrees/, a lane's
    worktree, anywhere below its top) is part of that desk, never a desk of its own, so that what a session or a
    worker may write there (a settings.json, tasks/ and lanes/ of its own) is never read as the principal's settings or
    records. '' when it may: elsewhere, or from the principal's own terminal (a desk the principal keeps inside
    another stays theirs to use, as hansa init only warns of it)."""
    if not session_or_run():
        return ""
    outer = outer_desk(root)
    if not outer:
        return ""
    return (f"{Path(os.path.abspath(str(root)))} lies inside the desk at {outer}, so hansa does not take it as a desk "
            f"of its own from a Claude Code session or a run; nothing was done (use that desk, or a desk outside it)")


def refuse_inner_desk(root) -> None:
    """Stop with inner_desk_problem's sentence when there is one."""
    problem = inner_desk_problem(root)
    if problem:
        raise SystemExit(f"hansa: {problem}")


def path_spellings(path: str) -> list:
    """A folder's path as given, with links resolved, and on macOS without /private in front when that leads
    to the same folder (cli.desk_spellings, for any folder)."""
    real = resolved(path) or path
    out = list(dict.fromkeys([path, real]))
    for x in (path, real):
        short = x.removeprefix("/private") if x.startswith("/private/") else ""
        if short and short not in out and resolved(short) == real:
            out.append(short)
    return out


def shared_writes(root, s: dict) -> list:
    """A line for each folder on a write list of this desk's lanes that is, is inside or holds one on a write list
    of another desk on the account's list (other_desks): a cache two desks' runs would share."""
    def writes(lanes) -> list:  # (lane, folder) for each full path on a lane's write list
        return [(n, x) for n, ln in (lanes.items() if isinstance(lanes, dict) else ()) if isinstance(ln, dict)
                for x in (ln["write"] if isinstance(ln.get("write"), list) else []) if isinstance(x, str) and x[:1] == "/"]
    mine, out = writes(s.get("lanes")), []
    for d in other_desks(root, for_fence=False) if mine else []:
        try:
            theirs = writes((read_json(Path(d) / "settings.json", {}) or {}).get("lanes"))
        except (OSError, AttributeError):
            continue
        out += [f"lane {n}'s write folder {x} is also on a write list of desk {d} (lane {m}, {y}): the two desks' "
                f"runs would share that cache; give each desk's lanes folders of their own, such as {DESK_CACHE}"
                for n, x in mine for m, y in theirs if _overlaps(x, y)]
    return out


def run_homes(env=None, *, own=None) -> list:
    """Keep the account's home first. Runs inherit HOME, which can name another folder of logins."""
    env = os.environ if env is None else env
    own = own or account_home()
    other = env.get("HOME") or ""
    if other != own and os.path.isabs(other) and os.path.isdir(other) and _seen(other) not in (_seen(own), _seen("/")):
        return [own, other]
    return [own]


def rules_problem(rules) -> str:
    """Why hansa may not start Claude Code with these rules: one would reach it as several (one_rule), named with
    the path it was made for (path_rule_problem); '' when each reaches it as itself."""
    for r in rules:
        # Hansa's by-name device denies include enable__mcp__claude-in-chrome. A bare name with internal
        # dashes is one argv value. Lane grants still go through refused_rule before reaching this check.
        if isinstance(r, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", r):
            continue
        if one_rule(r):
            continue
        m = re.match(r"^[A-Za-z_]+\(//(.*?)(/\*\*)?\)$", r) if isinstance(r, str) else None
        if m and path_rule_problem("/" + m.group(1)):
            return path_rule_problem("/" + m.group(1))
        return f"the rule {r} would reach Claude Code as more than one rule, as it splits them on commas and spaces"
    return ""


def argv_rules_problem(argv) -> str:
    """rules_problem for the rules of a Claude Code command line: the values after --allowedTools and
    --disallowedTools, up to the next option."""
    rules, on = [], False
    for x in argv:
        if x in ("--allowedTools", "--disallowedTools"):
            on = True
        elif x.startswith("--"):
            on = False
        elif on:
            rules.append(x)
    return rules_problem(rules)


ONE_RULE_WHY = ("would reach Claude Code as more than one rule, as it splits the list on commas and spaces outside "
                "parentheses, and every ')' closes them: give each rule as its own value, a tool name with at most "
                "one (...) part that closes at the end, with no ')' before a later space or comma")


def web_host_problem(host: str) -> str:
    """Why WebFetch may not be held to host, as it is not one public site's name: an address, this machine, a
    local or private network, or a wildcard over a suffix others share; '' for one it may."""
    name = host.lower()
    wild = name.startswith("*.")
    bare = name[2:] if wild else name
    last = bare.rstrip(".").rsplit(".", 1)[-1]
    if ("[" in name or ":" in name and re.fullmatch(r"[0-9a-f:.*]+", name)
            or re.fullmatch(r"0x[0-9a-f]*|[0-9]+", last.split(":")[0])):  # as a URL reads an IP address
        return ("is an address, not a site's name: WebFetch runs in Claude Code's own process, outside the sandbox, "
                "where an address can reach this machine or a private network; " + WEB_FETCH_HOW)
    if not is_host(host) or name.endswith(".") or ":" in name:
        return "is not a site's name alone; " + WEB_FETCH_HOW + " (no port)"
    local = next((x for x in LOCAL_SUFFIXES if bare == x or bare.endswith("." + x)), "")
    if local == "localhost":
        return ("names this machine, which WebFetch would reach from Claude Code's own process, outside the "
                "sandbox; " + WEB_FETCH_HOW)
    if local:
        return (f"is a name under .{local}, meant for a local or private network, which WebFetch would reach from "
                f"Claude Code's own process, outside the sandbox; " + WEB_FETCH_HOW)
    back = next((x for x in LOOPBACK_NAMES if bare == x or bare.endswith("." + x)), "")
    if back:
        return (f"is a name under {back}, which comes back as the address written in it or as this machine, which "
                f"WebFetch would reach from Claude Code's own process, outside the sandbox; " + WEB_FETCH_HOW)
    if not wild and "." not in bare:
        return ("is a name with no dot, which a resolver may complete to one on a local or private network, which "
                "WebFetch would reach from Claude Code's own process, outside the sandbox; " + WEB_FETCH_HOW)
    if wild and ("." not in bare or bare in SHARED_SUFFIXES):
        return (f"is a wildcard over the shared suffix .{bare}: every name under it belongs to someone else; "
                + WEB_FETCH_HOW)
    return ""


def web_rule_problem(rule: str) -> str:
    """Why an allowed-command rule cannot be on a lane's list, as it reaches the network outside the sandbox
    without being held to listed public sites; '' for one that may."""
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\((.*)\))?$", rule.strip())
    tool, arg = (m.group(1), m.group(2)) if m else ("", None)
    if tool == "WebFetch":
        host = arg[len("domain:"):] if arg and arg.startswith("domain:") else None
        if host is None or not host.strip("*.") or host in ("*", "*.*"):
            return ("lets a worker fetch any site from Claude Code's own process, outside the sandbox's network "
                    "list; " + WEB_FETCH_HOW)
        return web_host_problem(host)
    if tool.startswith("mcp__") or tool in MCP_TOOLS:
        return ("reaches an MCP server, which runs outside the sandbox and is not held to listed sites; a task that "
                "needs web access uses the lane's web tools")
    return ""


GIT_RULE_WHY = ("runs git, and git is handled by hansa (workers can already look at status, diffs and history, and "
                "hansa commits for them)")


def refused_rule(rule) -> str:
    """Why a rule cannot be on a lane's allowed commands: it is not one rule (one_rule), runs git, or reaches the
    network unheld (web_rule_problem); '' for one that may. Runs leave out one saved before it was refused."""
    if not isinstance(rule, str) or not one_rule(rule):
        return ONE_RULE_WHY
    return GIT_RULE_WHY if is_git_rule(rule) else web_rule_problem(rule)


def allow_fix(name: str, allow: list) -> str:
    """The coordinator's command that leaves a lane's allowed commands without the rules refused_rule refuses."""
    rest = [r for r in dict.fromkeys(r for r in allow if isinstance(r, str)) if not refused_rule(r)]
    return f"hansa lane set {name} allow " + (" ".join(shlex.quote(r) for r in rest) or "none")


def allow_problems(name: str, ln: dict) -> list:
    """The refused rules a lane's allowed commands hold (refused_rule), as one line naming each and the coordinator's
    command that removes them; [] for none. On the page it is a warning: only the coordinator changes lanes."""
    allow = ln.get("allow", []) if isinstance(ln, dict) else []
    if not isinstance(allow, list):
        return []
    bad = [(r, refused_rule(r)) for r in allow if refused_rule(r)]
    if not bad:
        return []
    fix = allow_fix(name, allow)
    return [f"lane {name}: " + "; ".join(f"allow {r if isinstance(r, str) else json.dumps(r)} {why}" for r, why in bad)
            + f"; runs leave {'it' if len(bad) == 1 else 'them'} out, and the coordinator removes "
            f"{'it' if len(bad) == 1 else 'them'} with: {fix}"]


def lane_warnings(s: dict) -> list:
    """What the page shows of the lanes' refused rules (allow_problems): it saves the rest all the same."""
    lanes = s.get("lanes") if isinstance(s.get("lanes"), dict) else {}
    return [x for name, ln in lanes.items() for x in allow_problems(name, ln)]


def web_sites(allow: list) -> tuple:
    """What a lane's allowed commands give of Claude Code's web tools: (the sites WebFetch reaches, whether
    WebSearch is given). Rules refused_rule refuses give nothing."""
    sites = [r[len("WebFetch(domain:"):-1] for r in allow
             if isinstance(r, str) and r.startswith("WebFetch(domain:") and not refused_rule(r)]
    return sites, any(isinstance(r, str) and re.match(r"^WebSearch(\(.*\))?$", r) and not refused_rule(r)
                      for r in allow)


def is_git_rule(rule: str) -> bool:
    """Whether an allowed-command rule runs git anywhere in it: also behind env, sudo, a variable,
    a path or a shell's -c."""
    m = re.match(r"^Bash\((.*)\)$", rule.strip())
    return any(w.strip("'\"").rsplit("/", 1)[-1].split(":", 1)[0] == "git" for w in (m.group(1).split() if m else []))


class KeyScrubError(ValueError):
    """The key was saved, but some published files still hold it."""


class SettingsError(ValueError):
    """Settings cannot be read; commands and the page must refuse until they are restored."""


# Terminal sequences that setup and check runners use for colours, cursor moves and titles.
ESCAPES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_DISPLAY_BREAKS = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_DISPLAY_CHARS = {
    **{n: f"\\x{n:02x}" for n in (*range(32), *range(127, 160))},
    **{n: f"\\u{n:04x}" for n in (0x061C, 0x200E, 0x200F, *range(0x2028, 0x202F), *range(0x2066, 0x206A))},
    **dict.fromkeys(range(0xD800, 0xE000), "\ufffd"),
    ord("\n"): r"\n", ord("\r"): r"\r", ord("\v"): r"\v", ord("\f"): r"\f", ord("\t"): r"\t", ord("·"): "-",
}
_DISPLAY_BLOCK_CHARS = {**_DISPLAY_CHARS, ord("\t"): "\t", ord("·"): "·"}

# A short-lived signature in an address is as good as the key that signed it, and hansa does not know it as a key.
# In every http(s) address with a host, the value of these query parameters is replaced, whole and in any case:
# X-Amz-Signature and X-Goog-Signature always; sig when sv, se or sp is beside it; Signature when GoogleAccessId
# and Expires are; jwt on a githubusercontent.com host with three base64url parts; and token, signature or sig
# with at least 16 base64url characters or percent escapes. The parameter's name, the host, the path, the other
# parameters and the text around the address stay. Only the query is read, never the fragment. A value hansa
# already replaced with a key's label (`[key of ...]`) is left as it is: the known keys go first.
# JSON escapes and HTML entities for the query separator, percent-encoded names, and one percent-encoded address
# in a query value are read without rewriting any of that syntax. Escaped slashes (`\/`) count as slashes.
_SIGNED_ADDRESS = re.compile(r"https?:(?://|\\/\\/)(?:\[key of [^\]\n]{0,200}\]|[^\s<>\"'`])+", re.IGNORECASE)
_SCHEME = re.compile(r"(?=https?:(?://|\\/\\/))", re.IGNORECASE)  # where a second address starts in one run
_QUERY_BOUNDARY = re.compile(r"\\u0026|&(?:amp;|#38;|#[xX]26;)?|#|\Z")  # separators and the end of the query
_PERCENT_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
_TRAILING_CHARS = ").,;:!?]}"  # a sentence's punctuation after an address, kept as it is
_VALUE_STOPS = frozenset(' "<>\\^{|}`')  # characters a query value cannot hold, besides control and non-ASCII
_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")
_GITHUB_ASSET_DOMAIN = "githubusercontent.com"
_AZURE_MARKS = frozenset(("sv", "se", "sp"))
_GOOGLE_MARKS = frozenset(("googleaccessid", "expires"))


def _signature_like(value: str) -> bool:
    """Whether a query value could be a signature: at least 16 base64url characters (letters, digits, dash,
    underscore, dot, tilde) or percent escapes in it."""
    units, i = 0, 0
    while i < len(value):
        if value[i] == "%" and len(value) >= i + 3 and all(c in string.hexdigits for c in value[i + 1:i + 3]):
            i += 3
        elif value[i].isascii() and (value[i].isalnum() or value[i] in "-_.~"):
            i += 1
        else:
            i += 1
            continue
        units += 1
        if units >= 16:
            return True
    return False


def _value_end(value: str, escaped: bool) -> int:
    """Where a query value ends: at the first character a query cannot hold, so text glued to the address
    (Chinese text, a pipe, an ANSI sequence, a JSON `\\"`) stays after it. `\\/` counts as a slash."""
    for i, ch in enumerate(value):
        if escaped and ch == "\\" and value.startswith("\\/", i):
            continue
        if not "!" <= ch <= "~" or ch in _VALUE_STOPS:
            return len(value[:i].rstrip(_TRAILING_CHARS))
    return len(value)


def _address_host(url: str) -> str:
    """The host of an address in lower case, without user information or port; a JSON-written `\\/` is a `/`."""
    rest = re.sub(r"^https?:(?://|\\/\\/)", "", url, count=1, flags=re.IGNORECASE)
    authority = re.split(r"[/?#]|\\/", rest, 1)[0]
    host = authority.rsplit("@", 1)[-1]
    if host.startswith("["):  # an IPv6 literal, where a port follows the bracket
        return host.split("]", 1)[0] + ("]" if "]" in host else "")
    return host.split(":", 1)[0].lower()


def _nested_signature_spans(value: str):
    """Read one percent-encoded address at the start of a value and map its signature spans back to the value."""
    # The longest supported scheme prefix is ten characters, or thirty when every character is escaped.
    if not _SCHEME.match(urllib.parse.unquote(value[:30])):
        return
    offsets = []
    parts = []
    start = 0
    for escape in _PERCENT_ESCAPE.finditer(value):
        byte = int(escape[0][1:], 16)
        # Keep escaped non-ASCII bytes inside the address and map them back to their original spelling.
        parts.extend((value[start:escape.start()], chr(byte) if byte < 0x80 else "~"))
        offsets.extend(range(start, escape.start()))
        offsets.append(escape.start())
        start = escape.end()
    parts.append(value[start:])
    offsets.extend(range(start, len(value) + 1))  # includes the end of the last decoded character
    address = _SIGNED_ADDRESS.match("".join(parts))
    if address:
        for first, last in _signature_spans(address[0], nested=False):
            yield offsets[first], offsets[last]


def _signature_spans(url: str, *, nested: bool):
    """The start and end of each signature value in one address, in order."""
    trimmed = url.rstrip(_TRAILING_CHARS)
    question = trimmed.find("?")
    if question < 0:
        return
    base = trimmed[:question]
    host = _address_host(base)
    if not host or "#" in base:
        return
    escaped = "\\/" in trimmed
    names = set()
    params = []
    start = question + 1
    for boundary in _QUERY_BOUNDARY.finditer(trimmed, start):
        name, equals, value = trimmed[start:boundary.start()].partition("=")
        lowered = urllib.parse.unquote(name).lower()
        names.add(lowered)
        if equals:
            params.append((lowered, start + len(name) + 1, value))
        if boundary[0] in ("#", ""):
            break
        start = boundary.end()
    for lowered, start, value in params:
        end = _value_end(value, escaped)
        head = value[:end]
        if head.startswith("["):  # a key's label or a signature already replaced
            continue
        drop = False
        if lowered in ("x-amz-signature", "x-goog-signature"):
            drop = True
        elif lowered == "jwt":
            # A backslash ends the JWT, including when it starts an escaped slash.
            head = head.partition("\\")[0]
            end = len(head)
            drop = host.endswith(_GITHUB_ASSET_DOMAIN) and bool(_JWT.fullmatch(head))
        elif lowered in ("token", "signature", "sig"):
            marked = ((lowered == "signature" and _GOOGLE_MARKS <= names)
                      or (lowered == "sig" and not _AZURE_MARKS.isdisjoint(names)))
            drop = marked or _signature_like(head)
        if drop:
            yield start, start + end
        elif nested:
            # The full query value can contain spaces inside a known key's label.
            for first, last in _nested_signature_spans(value):
                yield start + first, start + last


def _redact_address(url: str) -> str:
    """Rewrite only the recorded signature spans, preserving the address as it was written."""
    parts = []
    start = 0
    for first, last in _signature_spans(url, nested=True):
        parts.extend((url[start:first], "[redacted]"))
        start = last
    return "".join(parts) + url[start:] if parts else url


def _redact_addresses(text: str) -> str:
    """Replace the signature value of each signed address in `text` with `[redacted]`, as the comment above
    says; everything else in the address and around it stays as it is."""
    def redact_run(match):
        # one run can hold more than one address, with no space between them: `a...;https://b...`
        return "".join(part for part in map(_redact_address, _SCHEME.split(match.group(0))) if part)
    return _SIGNED_ADDRESS.sub(redact_run, text)


class Desk:
    def __init__(self, root) -> None:
        self.root = Path(root).resolve()
        self.given = Path(os.path.abspath(os.path.expanduser(str(root))))  # as it was spelled, links not followed
        self.settings_path = self.root / "settings.json"
        self.secrets_dir = self.root / "secrets"
        self.tasks_dir = self.root / "tasks"
        self.lanes_dir = self.root / "lanes"
        self.worktrees_dir = self.root / "worktrees"
        self.notes_dir = self.root / "notes"
        self.project_path = self.root / PROJECT_FILE
        self.state_dir = self.root / ".hansa"
        self.mod_dir = self.state_dir / "coordinator-mod"  # the coordinator's mod's files here (hansa/plugin.py)
        self.events_path = self.root / "events.jsonl"
        self.asks_path = self.root / "asks.json"
        self.gaps_path = self.state_dir / "gaps.json"
        self.paused_path = self.root / "PAUSED"
        self._mutex = threading.RLock()  # the desk lock, within this process
        self._held = 0
        self._lock_file = None
        self.after_merge_waits = {}  # automatic targets held: (batch and settings, reason code) already told
        # how many times this process wrote a task's or a release's record: a list of them read before it changed
        # may be out of date (hansa serve reads the tasks and the releases once a round, and again only after this)
        self.writes = 0
        self.failed_starts = {}  # stopped launches whose failed-start record may still need disk space
        self.blocked_write_errors = set()  # (task, event) already reported while a blocked write is pending

    @classmethod
    def find(cls, explicit: str | None = None, *, optional: bool = False) -> Desk | None:
        """Find a named or enclosing desk; optional returns None only when neither is given or found.
        A named folder that is not a desk (is_desk) is refused, so that nothing is written there."""
        if explicit or os.environ.get("HANSA_DESK"):
            desk = cls(explicit or os.environ["HANSA_DESK"])
            how = "--desk" if explicit else "HANSA_DESK"
            try:
                if desk.is_desk():
                    refuse_inner_desk(desk.root)
                    return desk
            except OSError as e:
                raise SystemExit(f"hansa: cannot read {desk.given}, named by {how} ({e.strerror or e})") from None
            raise SystemExit(f"hansa: {desk.given}, named by {how}, is not a desk (a desk needs settings.json, "
                             "tasks/ and either lanes/ or .hansa/), so nothing was done. Name the desk's own folder, "
                             "or make a new desk with hansa init DIR")
        here = Path.cwd().resolve()
        for d in (here, *here.parents):
            try:
                found = cls(d).is_desk()
            except OSError:  # a sandbox may close an enclosing desk to a run
                continue
            if found:
                refuse_inner_desk(d)  # a folder inside another desk is no desk of its own here, not even optional
                theirs = cls(d).foreign_desk()
                if not theirs:
                    return cls(d)
                if optional:
                    print(f"hansa: {theirs}", file=sys.stderr)
                    return None
                raise SystemExit(f"hansa: {theirs}")
        if optional:
            return None
        raise SystemExit("hansa: no desk here. Run inside a desk, pass --desk DIR, or set HANSA_DESK.")

    def foreign_desk(self) -> str:
        """For a desk found by walking up from the current folder: '' when it is this account's (or hansa runs as
        root, which runs the desk's commands as its account: hansa help linux-root), else the sentence that it is
        not taken. A desk named with --desk, HANSA_DESK or on the account's list of desks is not asked."""
        try:
            if _uid() == 0 or _owner(self.root) == _uid():
                return ""
        except OSError:
            return ""
        return (f"the desk at {self.root} belongs to another account, so hansa did not take it; if it is meant, "
                f"name it with --desk {shlex.quote(str(self.root))}")

    def is_desk(self) -> bool:
        """Claude Code also keeps settings.json and tasks/ in its own folder. Require one of the other
        folders hansa init makes too. A restored desk keeps lanes/ even before hansa rebuilds .hansa/."""
        return (self.settings_path.is_file() and self.tasks_dir.is_dir()
                and (self.lanes_dir.is_dir() or self.state_dir.is_dir()))

    # -- settings ---------------------------------------------------------
    def _saved_settings(self) -> dict:
        """Read a settings object, preserving the file whenever it needs attention."""
        try:
            loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError
            prices = loaded.get("prices")
            for pr in (prices.values() if isinstance(prices, dict) else ()):
                if isinstance(pr, dict) and any(k in PRICE_FIELDS and isinstance(v, (int, float))
                                               and not _finite_number(v) for k, v in pr.items()):
                    raise ValueError
            return loaded
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise SettingsError(f"cannot read {self.settings_path} as a UTF-8 JSON object with finite prices; "
                                "stop hansa serve, keep a copy of the file, then restore a known-good settings.json "
                                "or repair it and its read permissions (hansa help desk-files); reload the page and "
                                "restart hansa serve") from None

    def settings(self) -> dict:
        s = default_settings()
        loaded = self._saved_settings()
        from .alert_push import migrate
        loaded = migrate(self, loaded)
        mailbox_settings(loaded)
        s.update(loaded)
        # Only a page save records this choice; an absent or hand-edited value sends English.
        s["alert_language"] = loaded.get("alert_language") if loaded.get("alert_language") in ("en", "zh") else "en"
        s = current_settings(s)
        migrate_releases(s)
        for ln in (s["lanes"].values() if isinstance(s.get("lanes"), dict) else []):
            # a merge_check of only spaces, written by hand, is unset, as hansa lane set makes it: never a command
            if isinstance(ln, dict) and isinstance(ln.get("merge_check"), str) and not ln["merge_check"].strip():
                del ln["merge_check"]
        return s

    def settings_rev(self) -> str:
        """Changes whenever settings.json does, so a page saves only over the settings it loaded."""
        try:
            return hashlib.sha256(self.settings_path.read_bytes()).hexdigest()[:16]
        except OSError:
            return ""

    def save_settings(self, new: dict, by: str = "", rev: str | None = None, dry: bool = False,
                      command: str = "") -> list:
        """rev: the settings_rev() the change was made on; a save over newer settings is refused, before any other
        check. dry: only judge it, writing nothing."""
        with self.lock():
            if rev is not None and rev != self.settings_rev():
                return ["the settings changed since this page loaded them (another tab or a command); "
                        "press Reload, then make the change again"]
            try:
                old = self.settings()
                language_saved = "alert_language" in self._saved_settings()
            except SettingsError as e:
                return [str(e)]
            language_given = isinstance(new, dict) and "alert_language" in new
            mailbox_key = ""
            if isinstance(new, dict):
                new = current_settings(new)
                # Trim the page's input, but keep line breaks and controls for validation to refuse.
                if by == "page" and isinstance(new.get("desk_name"), str) and not _has_control(new["desk_name"]):
                    new["desk_name"] = new["desk_name"].strip()
                # Older pages omit this field: an unrelated save must keep the principal's choice.
                new.setdefault("alert_language", old["alert_language"])
                new.setdefault("alert_push", old["alert_push"])
                new.setdefault("desk_name", old["desk_name"])
                new.setdefault("settings_from_outside", old["settings_from_outside"])
                new.setdefault("helpers_effort", old["helpers_effort"])
                if by == "page":
                    new["bench"] = old["bench"]
                mailbox_key = mailbox_settings(new)
                if by == "page" and isinstance(new.get("release_forbidden_except"), list):
                    new["release_forbidden_except"] = [x for x in new["release_forbidden_except"]
                        if not (isinstance(x, dict) and set(x) == {"entry", "lanes"}
                                and isinstance(x["entry"], str) and not x["entry"].strip() and x["lanes"] == [])]
                # A page or command loaded the normalized spelling of an invalid value still in the file.
                if not isinstance(new.get("release_mailboxes", False), bool):
                    saved = self._saved_settings()
                    if (isinstance(saved, dict) and "release_mailboxes" not in saved and "release_test_mailboxes" in saved
                            and type(new["release_mailboxes"]) is type(saved["release_test_mailboxes"])
                            and new["release_mailboxes"] == saved.get("release_test_mailboxes")):
                        mailbox_key = "release_test_mailboxes"
                migrate_releases(new)
            first = page_list_problems(new, old, self.root) if by == "page" and isinstance(new, dict) else []
            if first:
                return first
            if by != "page":  # the principal's alone: a command that changes them changes nothing
                theirs = [k for k in PRINCIPAL_ONLY if new.get(k, []) != old.get(k, [])]
                if theirs:
                    return [f"{k} is the principal's, set only on the web page (Settings); ask with hansa ask"
                            for k in theirs]
                listed = new.get("workers_may_not_read", [])
                was = old.get("workers_may_not_read") if isinstance(old.get("workers_may_not_read"), list) else []
                gone = [x for x in was if not isinstance(listed, list) or x not in listed]
                if gone:  # the coordinator adds to it (hansa hide); taking an entry out gives workers it back
                    return [f"only the principal removes an entry of what workers may not read, on the web page "
                            f"(Settings): {', '.join(map(str, gone))}; ask with hansa ask"]
                # who added each entry is hansa's record: only hansa hide writes it, whatever a caller passes
                new = {k: v for k, v in new.items() if k != HIDDEN_BY}
                if HIDDEN_BY in old:
                    new[HIDDEN_BY] = old[HIDDEN_BY]
            else:  # each lane the page lists, recorded as it is now: it goes out without asking only while it still is
                lanes = new.get("lanes") if isinstance(new.get("lanes"), dict) else {}
                new = {**new, "releases_without_asking": record_listed(new.get("releases_without_asking", []), lanes,
                                                                       old.get("releases_without_asking")),
                       # each forbidden-word exception counts on a lane only while it has this repository and base
                       "release_forbidden_except": record_exceptions(new.get("release_forbidden_except", []), lanes,
                                                                     old.get("release_forbidden_except")),
                       "alert": stamp_alert(new.get("alert", old.get("alert")), old.get("alert"), self.root)}
                # who added each entry is hansa's record, not the page's: kept for the entries the page still lists
                listed = new.get("workers_may_not_read") if isinstance(new.get("workers_may_not_read"), list) else []
                hidden = {x: v for x, v in hidden_by(old).items() if x in listed}
                new = {k: v for k, v in new.items() if k != HIDDEN_BY}
                if hidden:
                    new[HIDDEN_BY] = hidden
            # the page cannot change lanes: a refused rule one holds is the coordinator's to remove, not the page's
            page = by == "page" and new.get("lanes") == old.get("lanes")
            problems = (validate(new, self.root, page=page, before=old, mailbox_key=mailbox_key)
                        + [x for x in [compact_order_problem(new, old)] if x]
                        + self.keys_in_release(old, new)
                        + self.keys_in_alert(old, new) + answer_names(old, new))
            from .alert_push import entries as push_entries, private_metadata_problems
            problems += private_metadata_problems(self, push_entries(new))
            problems += self.keys_in_desk_name(new.get("desk_name", ""))
            lanes = new.get("lanes")
            for name, ln in (lanes.items() if isinstance(lanes, dict) else []):
                before = old["lanes"].get(name)
                if isinstance(ln, dict) and before and ln.get("base", "main") != before.get("base", "main"):
                    # Started work must keep its destination and the lane its merge check holds.
                    tasks = self.tasks()
                    held = [m["id"] for m in tasks if task_uses_lane(m, name)
                            and (m["state"] in STARTED or awaiting_review(m))]
                    if tasks.broken:  # any of them may be of this lane
                        problems.append(f"lane {name}: cannot change base: {self.broken_text(tasks.broken)}")
                    if held:
                        problems.append(f"lane {name}: cannot change base while {', '.join(held)} is running, merging "
                                        "or finished and waiting for review; merge or close them first (hansa merge / "
                                        "hansa close; stop running work with hansa cancel)")
                if isinstance(ln, dict) and ln.get("merge_lane") and not (old["lanes"].get(name) or {}).get("merge_lane"):
                    work = [m["id"] for m in self.tasks() if m.get("lane") == name and m["state"] in UNFINISHED]
                    if work:
                        problems.append(f"lane {name}: cannot become a merge lane while {', '.join(work)} is queued "
                                        "or running there; a merge lane takes no work")
                if isinstance(ln, dict) and ln.get("verify_for"):
                    work = [m["id"] for m in self.tasks() if m.get("lane") == name
                            and m["state"] in UNFINISHED and m.get("kind") != "verify"]
                    if work:
                        problems.append(f"lane {name}: cannot become a verify lane while {', '.join(work)} is queued "
                                        "or running there; a verify lane takes only verifications")
            if problems or dry:
                return problems
            # Only a page that names the field records a first choice, never an older page or a coordinator.
            if not language_saved and (by != "page" or not language_given):
                old = {k: v for k, v in old.items() if k != "alert_language"}
                new = {k: v for k, v in new.items() if k != "alert_language"}
            changed = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
            # A deferred Bark upgrade keeps its original setting until the
            # principal saves a Bark address. Never apply an old page's value.
            saved = self._saved_settings()
            legacy = {"alert_bark": saved["alert_bark"]} if "alert_bark" in saved else {}
            to_save = {**new, **legacy}
            # Materializing fallback prices would make them override the account's table.
            if "prices" not in saved and new["prices"] == SETTING_SPECS["prices"].default:
                del to_save["prices"]
            write_json(self.settings_path, to_save)
            if by == "page":
                states = self.provider_state()
                for name, provider in new["providers"].items():
                    if (states.get(name) or {}).get("model_since") and \
                            provider.get("model") != (old["providers"].get(name) or {}).get("model"):
                        self.set_provider_state(name, model_since=0, model_unknown="")
            from .history import record
            record(self, old, new, by, command)
            for name, provider in new["providers"].items():
                if adapter_kind(provider) and self.has_key(name):
                    self._clear_key(name, by)
            if changed:
                self.event("settings_saved", by=by, changed=changed)
            if {"helpers_model", "helpers_effort"} & set(changed):  # the running coordinator's next helper uses them
                from .cli import refresh_helpers
                refresh_helpers(self)
        self.ready_news()
        return []

    def hide(self, paths: list, by: str = "coordinator") -> tuple:
        """hansa hide: add each path to what workers may not read, in turn, if a page save of the settings with it
        added would be taken (save_settings, dry): any problem that save has refuses the path, in its words, one
        already in the settings too. Each addition is recorded as by `by`; only the list and that record are
        written. ([entries added], [(path, the entry it already is)], [(path, [why, ...])], [the page's warnings])."""
        added, there, refused = [], [], []
        with self.lock():
            s = self.settings()
            listed = s.get("workers_may_not_read")
            if not isinstance(listed, list):
                return [], [], [(x, [DENY_LIST_WHY]) for x in paths], []
            listed, hidden = list(listed), hidden_by(s)
            for x in paths:
                kept = deny_split([x], self.root, s.get("lanes"))[0]
                same = next((e for e in listed if isinstance(e, str) and e.startswith("/") and kept
                             and _seen(stored(e)) == _seen(kept[0])), None)
                if same is not None:  # however it is spelled
                    there.append((x, same))
                    continue
                entry = kept[0] if kept else x
                why = self.save_settings({**s, "workers_may_not_read": listed + [entry]}, by="page", dry=True)
                if why:
                    refused.append((x, why))
                else:
                    listed.append(entry)
                    hidden[entry] = {"by": by, "at": now()}
                    added.append(entry)
            if added:  # not save_settings: every other setting stays as the disk has it, and the record is hansa's
                saved = self._saved_settings()
                mailbox_settings(saved)
                write_json(self.settings_path, {**saved,
                                                "workers_may_not_read": listed, HIDDEN_BY: hidden})
                from .history import record
                record(self, {"workers_may_not_read": s["workers_may_not_read"]},
                       {"workers_may_not_read": listed}, by, "hansa hide")
        if added:
            self.event("settings_saved", by=by, changed=["workers_may_not_read", HIDDEN_BY])
            self.ready_news()
        for x in added:
            self.event("no_read_added", path=x, by=by)
        return added, there, refused, lane_warnings(s) if added else []

    def keys_in_release(self, old: dict, new: dict) -> list:
        """A new or changed release command or description holding a known key is refused: stored and shown as written."""
        lanes, before = new.get("lanes"), old.get("lanes") or {}
        out = []
        for name, ln in (lanes.items() if isinstance(lanes, dict) else []):
            was = lane_targets(before.get(name))
            for target, t in lane_targets(ln).items():
                about = t.get("about")
                if isinstance(about, str) and about != (was.get(target) or {}).get("about"):
                    found = self.keys_in(about)
                    if found:
                        out.append(f"lanes.{name}: the description of target {target} holds the key of "
                                   f"{', '.join(found)}, and a description is stored and shown as written; "
                                   "remove the key from the description")
                for field, label in (("command", "release command"), ("watch", "watch command")):
                    cmd = t.get(field)
                    if not isinstance(cmd, str) or cmd == (was.get(target) or {}).get(field):
                        continue
                    found = self.keys_in(cmd)
                    if found:
                        out.append(f"lanes.{name}: the {label}{' of target ' + target if target else ''} holds "
                                   f"the key of {', '.join(found)}, and a {label} is stored and shown as written; "
                                   "have the command read the key from where the tool keeps it (its own login or "
                                   "configuration file, or a file the command reads) instead")
        return out

    def keys_in_alert(self, old: dict, new: dict) -> list:
        """A new or changed alert command that holds a key the desk knows: refused, as the command is stored and
        shown as written (in the settings, on the page)."""
        cmd = (new.get("alert") or {}).get("command") if isinstance(new.get("alert"), dict) else None
        if not isinstance(cmd, str) or cmd == ((old.get("alert") or {}).get("command")):
            return []
        found = self.keys_in(cmd)
        return [f"the alert command holds the key of {', '.join(found)}, and it is stored and shown as written; have "
                "the command read the key from a file instead"] if found else []

    def keys_in_desk_name(self, name) -> list:
        """Names go into public headings and push groups: keep saved keys out while names are published."""
        if not isinstance(name, str) or not name:
            return []
        private = list(self.keys().values())
        try:
            private.append((self.state_dir / "web-token").read_text(encoding="utf-8").strip())
        except FileNotFoundError:
            pass
        return ["desk_name must not contain a saved key"] if any(key and key in name for key in private) else []

    # -- keys -------------------------------------------------------------
    def key_file(self, provider: str) -> Path:
        if not NAME.match(provider):
            raise ValueError(f"bad provider name: {provider!r}")
        return self.secrets_dir / f"{provider}.key"

    def has_key(self, provider: str) -> bool:
        f = self.key_file(provider)
        return f.is_file() and f.stat().st_size > 0

    def read_key(self, provider: str) -> str:
        return self.key_file(provider).read_text(encoding="utf-8").strip()

    def _clear_key(self, provider: str, by: str = "") -> None:
        from .history import record
        with self.lock():
            f = self.key_file(provider)
            old = self.read_key(provider) if f.exists() else ""
            f.unlink(missing_ok=True)
            record(self, {"providers": {provider: {"key": old}}},
                   {"providers": {provider: {"key": ""}}}, by)
        self.event("key_removed", provider=provider, by=by)

    def write_key(self, provider: str, value: str, by: str = "") -> None:
        from .history import record
        from .rests import end_rest
        from .run import login_rest
        entry = self.settings()["providers"].get(provider, {})
        if isinstance(entry, dict) and "connection" in entry and value.strip():  # clearing an old own file stays possible
            raise ValueError(f"provider {provider}: uses the connection of {entry['connection']}, whose key it runs with; "
                             f"save the key for {entry['connection']}")
        if adapter_kind(used := provider_entry(self.settings(), provider)):
            raise ValueError(f"provider {provider}: {used['kind']} has no key")
        f = self.key_file(provider)
        self.secrets_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.secrets_dir, 0o700)
        if not value.strip():
            self._clear_key(provider, by)
            self.ready_news()
            return
        problem = key_problem(value.strip())
        if problem:
            raise ValueError(problem)
        with self.lock():  # a provider check compares and records under the same lock
            old = self.read_key(provider) if f.exists() else ""
            write_text(f, value.strip() + "\n", mode=0o600, follow_symlinks=False)
            record(self, {"providers": {provider: {"key": old}}},
                   {"providers": {provider: {"key": value.strip()}}}, by)
            end_rest(self, provider, credit=True, model=True)
            # the entries that use this key through `connection` rested with it for its credit, login or key: back
            # too (their own unknown-model and usage rests stay)
            states = self.provider_state()
            for n in connection_users(self.settings(), provider):
                st = states.get(n) or {}
                if st.get("credit_since") or login_rest(st):
                    end_rest(self, n, credit=True)
            failed = self.scrub(value.strip(), provider)
        self.event("key_set", provider=provider, by=by)
        self.ready_news()
        if failed:
            paths = ", ".join(str(f.relative_to(self.root)) for f in failed)
            raise KeyScrubError(self.redact(f"The key was saved, but these files still hold it: {paths}. "
                                           "Fix them and save the key again to scrub them again."))

    PUBLISHED = ("task.md", "note.md", "result.md", "run.json", "run.err", "setup.log", "check.log", "meta.json", "merge-check.log",
                 "merge-setup.log", "merge-check.err")

    def scrub(self, key: str, provider: str) -> list[Path]:
        """Take a newly saved key out of what hansa has already written down (text that was not a key
        when it was written): the task folders, the requests, added gaps, the providers' stored checks and rest texts
        (providers.json; the caller holds the desk lock, under which set_provider_state writes it) and the
        lanes' kept try output. The event log only ever grows, so it keeps it. Return paths that could
        not be scrubbed."""
        tasks = self.tasks_dir.iterdir() if self.tasks_dir.is_dir() else []
        lanes = list(self.lanes_dir.iterdir()) if self.lanes_dir.is_dir() else []
        key_bytes, marker = key.encode("utf-8"), f"[key of {provider}]"
        failed = []
        for f in [self.asks_path, self.gaps_path, self.state_dir / "providers.json",
                  *(d / name for d in tasks for name in self.PUBLISHED),
                  *(d / name for d in lanes for name in ("try.log", "merge-check-try.log"))]:
            if f.name not in ("meta.json", "asks.json", "gaps.json", "providers.json"):
                try:
                    data = f.read_bytes()
                except OSError:
                    continue
                changed = data.replace(key_bytes, marker.encode("utf-8"))
                if changed != data:
                    try:
                        write_bytes(f, changed)
                    except OSError:
                        failed.append(f)
                continue
            try:
                text = f.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            # JSON stores a key with a backslash or a double quote in it escaped, so the key is replaced in the
            # parsed strings (values and names), whatever escapes wrote them
            try:
                data = json.loads(text)
            except json.JSONDecodeError:  # left as it is, and named when it holds the key as typed or escaped
                if any(form in text for form in (key, json.dumps(key, ensure_ascii=False)[1:-1], json.dumps(key)[1:-1])):
                    failed.append(f)
                continue
            # whether it holds the key is told by the parsed data, not by the text, whose escapes can look like a key
            scrubbed = _replace_in_strings(data, key, marker)
            outside = _held_outside_strings(data, key)
            if scrubbed == data and not outside:
                continue
            self.writes += f.name == "meta.json"
            if outside:  # held outside a string (a number, say): it cannot be replaced there, so left as it is, and named
                failed.append(f)
                continue
            try:
                write_json(f, scrubbed)
            except OSError:
                failed.append(f)
        return failed

    def raw_dir(self, tid: str) -> Path:
        """Where a task's processes write before hansa removes keys from what they wrote: under
        .hansa/, which no agent may read. hansa publishes it into the task's folder when they end."""
        d = self.state_dir / "runs" / tid
        d.mkdir(parents=True, exist_ok=True)
        return d

    def keys(self) -> dict:
        """Stored provider, channel, desk and account secrets, for checking text against."""
        out = {}
        from .alert_push import keys as push_keys
        from .release import code_key_file
        files = [(f.stem, f) for f in sorted(self.secrets_dir.glob("*.key"))]
        files += [("alert-bark", self.secrets_dir / "alert-bark.device-key"),
                  ("the page", self.state_dir / "web-token"), ("release codes", code_key_file(self))]
        for name, f in files:
            try:
                k = f.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                continue
            if len(k) >= 8:  # shorter strings would match ordinary text
                out[name] = k
        lists = [desks_file()]
        with contextlib.suppress(OSError):
            recorded = server_desks_file(self)
            if recorded is not None:
                lists.append(recorded)
        for listed in dict.fromkeys(lists):
            with contextlib.suppress(OSError, ValueError):  # only read and validate the file
                token = _read_web_token(account_web_token_file(listed=listed))
                first = out.get("the account's page")
                if token and token != first:
                    out["the server's account page" if first else "the account's page"] = token
        out.update(push_keys(self))
        return out

    def keys_in(self, text: str) -> list:
        """Names of the secrets that appear in this text."""
        return sorted(n for n, k in self.keys().items() if k in text)

    def redact(self, text: str) -> str:
        for n, k in sorted(self.keys().items(), key=lambda item: len(item[1]), reverse=True):
            text = text.replace(k, f"[key of {n}]")
        return _redact_addresses(text)

    @staticmethod
    def display_text(text: str, *, indent: str | None = None, width: int | None = 200,
                     strip_escapes: bool = False, quote: bool = False, as_written: bool = False) -> str:
        """Render one span for display, with control characters written out.

        With indent, keep line breaks as indented newlines and allow tabs. Width caps each displayed
        line before its indent. In one-line mode, quote spans containing a middle dot, which hansa
        uses as a separator. With quote, always quote the span and write out colons in step labels;
        with as_written keep one line as written instead: no quoting, a middle dot, a double quote
        and a tab kept, and its control characters and line breaks written out.
        Setup and check output can also omit terminal sequences. Redact keys before calling this.
        """
        if strip_escapes:
            text = ESCAPES.sub("", text)
        table = _DISPLAY_CHARS if indent is None and not as_written else _DISPLAY_BLOCK_CHARS
        force_quotes = quote and indent is None and not as_written

        def line_text(line):
            quoted = force_quotes or (indent is None and not as_written and "·" in line)
            if force_quotes:
                line = line.replace("\\", r"\\")
            said = line.translate(table)
            if quoted:
                said = said.replace('"', r'\"')
            if force_quotes:
                said = said.replace("next:", r"next\x3a").replace("下一步：", r"下一步\uff1a")
            room = None if width is None else width - (2 if quoted else 0)
            if room is not None and len(said) > room:
                said = said[:room - 1] + "…"
            return f'"{said}"' if quoted else said

        if indent is None:
            return line_text(text)
        return "\n".join(indent + line_text(line) for line in _DISPLAY_BREAKS.split(text))

    # -- log, lock, pause -------------------------------------------------
    def event(self, kind: str, **fields) -> None:
        def clean(v):
            return self.redact(v) if isinstance(v, str) else [clean(x) for x in v] if isinstance(v, list) else v
        line = json.dumps({"ts": now(), "event": kind, **{k: clean(v) for k, v in fields.items()}}, ensure_ascii=False)
        append_event(self.events_path, line)
        if kind in ALERTED:  # what waits for the principal, for the principal's own alert command (hansa/alert.py)
            from .alert import from_event
            try:
                from_event(self, kind, fields)
            except Exception as e:  # noqa: BLE001 - an alert never keeps an event from being recorded
                append_event(self.events_path, json.dumps(
                    {"ts": now(), "event": "alert_error", "error": self.redact(str(e))[:300]}, ensure_ascii=False))

    @contextlib.contextmanager
    def lock(self):
        """The desk lock: one holder at a time across processes and threads; a holder may take it again."""
        with self._mutex:
            if not self._held:
                if os.environ.get("HANSA_MERGING"):  # waiting would never end: the merge running the hook holds it
                    raise SystemExit("hansa: this runs in a git hook of a hansa merge, which holds the desk until the merge "
                                     "ends; commands that change the desk cannot run here")
                self.state_dir.mkdir(mode=0o700, exist_ok=True)
                self._lock_file = open(self.state_dir / "lock", "w")
                fcntl.flock(self._lock_file, fcntl.LOCK_EX)
            self._held += 1
            try:
                yield
            finally:
                self._held -= 1
                if not self._held:
                    fcntl.flock(self._lock_file, fcntl.LOCK_UN)
                    self._lock_file.close()
                    self._lock_file = None

    def paused(self) -> str | None:
        try:
            return self.paused_path.read_text(encoding="utf-8").strip() or "paused"
        except FileNotFoundError:
            return None

    def pause(self, reason: str, by: str = "") -> None:
        write_text(self.paused_path, reason.strip() + "\n")
        self.event("paused", reason=reason, by=by)

    def resume(self, by: str = "") -> None:
        self.paused_path.unlink(missing_ok=True)
        self.event("resumed", by=by)

    def kept_folder(self, real, st) -> str:
        """Where hansa keeps an open file private, by resolved path or private hard link."""
        for d in (self.state_dir, self.secrets_dir):
            top = os.path.realpath(d)
            if real and (real == top or real.startswith(top.rstrip(os.sep) + os.sep)):
                return f"the desk's {d.name}/"
        held = [(self.state_dir / n, "the desk's .hansa/") for n in ("web-token", "alerts.json")]
        held += [(Path(r, n), "the desk's secrets/") for r, _, ns in os.walk(self.secrets_dir) for n in ns]
        held.append((account_web_token_file(), "the account's hansa state folder"))
        for s, folder in held:
            try:
                if os.path.samestat(st, os.stat(s)):
                    return folder
            except OSError:
                pass
        if st.st_nlink > 1:  # Only a hard link can share an inode with a file deep in the run records.
            index = getattr(_LOOK, "state_links", {})
            if self.state_dir not in index:
                inodes = set()
                for root, _, files in os.walk(self.state_dir):
                    for name in files:
                        if info := _name_stat(os.path.join(root, name)):
                            inodes.add((info.st_dev, info.st_ino))
                index[self.state_dir] = inodes
            if (st.st_dev, st.st_ino) in index[self.state_dir]:
                return "the desk's .hansa/"
        return ""

    # -- tasks ------------------------------------------------------------
    def attachment_dir(self, tid: str) -> Path:
        """Queue-time copies, kept in state so every run's sandbox denies reading them."""
        return self.state_dir / "attachments" / tid

    def _task_folders(self) -> list[str]:
        with os.scandir(self.tasks_dir) as entries:
            return [entry.name for entry in entries if entry.is_dir()]

    def new_task(self, text: str, **opts) -> str:
        text = text.strip()
        if not text:
            raise SystemExit("hansa: the task text is empty; nothing was queued")
        with self.lock():  # a key saved meanwhile is either known here or scrubbed from the task after
            from . import after, goals
            after.validate(self, opts)
            if opts.get("parent"):
                parent = read_related(self.tasks_dir / opts["parent"] / "meta.json")
                opts["goal"] = parent.get("goal", "")
            elif opts.get("goal"):
                goals.goal(self, opts["goal"], open_only=True)
            lane = opts.get("lane")
            why = work_lane_problem(self.settings(), lane, verifying=opts.get("kind") == "verify")
            if why:
                raise SystemExit(f"hansa: {why}; nothing was queued")
            from .attach import snapshot
            attachments = snapshot(self, opts.pop("attach", ()) or (), opts.pop("attachments_from", ""))
            text = self.redact(text)  # a worker never gets a key in its task
            self.tasks_dir.mkdir(exist_ok=True)
            if opts.get("session"):  # the desk's first sign of a coordinator, maybe: seen new before it
                from .up import mark_new
                mark_new(self)
            ids = [int(name[1:]) for name in self._task_folders() if name[1:].isdigit()]
            number = max(ids, default=0) + 1
            while os.path.lexists(self.tasks_dir / (tid := f"t{number:04d}")):
                number += 1  # a file can occupy this name without being a task
            d = self.tasks_dir / tid
            d.mkdir()
            write_text(d / "task.md", text + "\n")
            if attachments:
                folder = self.attachment_dir(tid)
                folder.mkdir(parents=True)
                for name, data in attachments:
                    write_bytes(folder / name, data)
                opts["attachments"] = [{"name": name, "size": len(data)} for name, data in attachments]
            title = self.redact(opts.pop("title", ""))
            title = title if title.strip() else text.splitlines()[0][:80]
            meta = {"id": tid, "title": title, "state": "queued", "created": now(),
                    "lane": "", "effort": "", "model": "", "max_turns": 0, "attempts": []}
            meta.update({k: v for k, v in opts.items() if v not in (None, "")})
            own = self.settings()["lanes"].get(meta["lane"]) if meta["lane"] else None
            if isinstance(own, dict) and own.get("repo") and not meta.get("repo"):  # its lane's repository now:
                meta["repo"] = resolved(own["repo"]) or own["repo"]  # a lane made again elsewhere is not the task's
            write_json(d / "meta.json", meta)
            self.writes += 1
        self.event("task_added", task=tid, lane=meta["lane"])
        return tid

    def _meta_path(self, tid: str) -> Path:
        # Check before joining the path: aliases can read another folder (or keep a different case in a merge).
        if not re.fullmatch(r"t[0-9]+", tid):
            self._no_task(tid)
        return self.tasks_dir / tid / "meta.json"

    def meta(self, tid: str) -> dict:
        path = self._meta_path(tid)
        try:
            m = read_task_object(path)
        except DeskRecordError:
            raise BrokenTaskRecord(f"hansa: {self.broken_text([tid])}") from None
        if m is None:
            self._no_task(tid)
        return m

    def broken_text(self, ids) -> str:
        """What to do about task records that are no JSON objects; '' for none."""
        files = ", ".join(self.display_text(str(self.tasks_dir / x / "meta.json"), width=None) for x in ids)
        return files and (f"broken task record: {files} cannot be read as a JSON object. Repair the file or put back a "
                          "good copy (one from before the task started only once its worker has ended); hansa serve then goes on from what it says, without a restart")

    def merge_task(self, tid: str) -> dict:
        """A named task must be readable to merge it or link a to-do to it."""
        path = self._meta_path(tid)
        try:
            m = read_task_record(path)
        except (OSError, ValueError):
            raise SystemExit(f"hansa: task {tid}'s record could not be read ({path})") from None
        if m is None:
            self._no_task(tid)
        return m

    def _no_task(self, tid: str) -> None:
        message = f"hansa: no task {tid}; use the exact task id: lowercase t followed by digits (for example t0001)"
        match = re.fullmatch(r"[tT]([0-9]+)", tid)
        if match:
            number = match[1].lstrip("0")
            # Only inspect names and existence, never read a task through an invalid id. No integer size limit.
            for path in sorted(self.tasks_dir.glob("t[0-9]*")):
                if (re.fullmatch(r"t[0-9]+", path.name) and path.name != tid
                        and path.name[1:].lstrip("0") == number and (path / "meta.json").is_file()):
                    message += f"; did you mean {path.name}?"
                    break
        raise SystemExit(message)

    def update(self, tid: str, **fields) -> dict:
        return self.change(tid, lambda m: fields)

    def change(self, tid: str, decide) -> dict | None:
        """Read a task, decide and write in one step under the lock. decide(meta) returns the
        fields to set, or None to leave the task as it is (then this returns None)."""
        with self.lock():
            m = self.meta(tid)
            fields = decide(m)
            if fields is None:
                return None
            m.update(fields)
            write_json(self.tasks_dir / tid / "meta.json", m)
            self.writes += 1
        return m

    def transition(self, tid: str, states, **fields) -> dict | None:
        """Set these fields only while the task is in one of these states; None when it has moved on."""
        return self.change(tid, lambda m: fields if m["state"] in states else None)

    def tasks(self, *, strict: bool = False, read_record=None) -> list:
        """List task folders in order. Only the dispatcher supplies a reader for each folder name."""
        out, broken = TaskList(), []
        for name in sorted(self._task_folders()) if self.tasks_dir.is_dir() else []:
            path = self.tasks_dir / name / "meta.json"
            try:
                m = (read_desk_record(path, dict) if strict else read_record(name) if read_record is not None
                     else read_task_object(path))
            except DeskRecordError:
                if strict:
                    raise
                broken.append(name)
                continue
            if m is not None:
                out.append(m)
        out.broken = broken
        return out

    # -- provider state, asks, web token ------------------------------------
    def provider_state(self) -> dict:
        from .rests import include
        return include(self, read_json(self.state_dir / "providers.json", {}) or {})

    def set_provider_state(self, name: str, **fields) -> None:
        with self.lock():
            st = read_json(self.state_dir / "providers.json", {}) or {}
            st.setdefault(name, {}).update(fields)
            self.state_dir.mkdir(mode=0o700, exist_ok=True)
            write_json(self.state_dir / "providers.json", st)

    def asks(self, *, strict=False) -> list:
        if not strict:
            return read_json(self.asks_path, []) or []
        rows = read_desk_record(self.asks_path, list)
        if rows is None:
            if self.asks_path.is_symlink():
                raise DeskRecordError(self.asks_path)
            return []
        for a in rows:
            if (not isinstance(a.get("id"), int) or not isinstance(a.get("text"), str)
                    or not a["text"].strip() or not isinstance(a.get("holds_task") or "", str)):
                raise DeskRecordError(self.asks_path)
        return rows

    def ask_merge_targets(self, asks: list, tasks: list) -> tuple:
        """From a listing, find the retry to name in each to-do and the to-do numbers to show on each task."""
        from .after import latest_retries, retry_roots
        links = [a for a in asks if a.get("holds_task") and not a.get("closed")]
        if not links:
            return {}, {}
        by_id = {m["id"]: m for m in tasks}
        linked = {a["holds_task"] for a in links}
        roots = retry_roots([*by_id, *linked], by_id.get)
        by_root = {}
        for a in links:
            if root := roots[a["holds_task"]]:
                by_root.setdefault(root, []).append(a["id"])
        holds = {tid: by_root[root] for tid, root in roots.items() if root in by_root}
        targets = {}
        for tid, (latest, _) in latest_retries(linked, tasks, follow_restored=True).items():
            if roots[tid]:
                targets[tid] = latest if roots.get(latest) == roots[tid] else tid
        return targets, holds

    def merge_hold(self, tid: str, *, warn=None, past: bool = False) -> tuple:
        """Read only open links and their shared ancestry with the candidate. At landing the desk is locked.
        Return the live reason and close commands, or the past-tense note and no command for a stopped merge."""
        from .after import retry_roots
        try:
            asks = self.asks(strict=True)
        except (OSError, ValueError):
            if warn:
                warn(f"the to-dos' record could not be read ({self.asks_path}), so no to-do holds this merge")
            return "", ""
        links = [a for a in asks if a.get("holds_task") and not a.get("closed")]
        if not links:
            return "", ""

        def read(task):
            try:
                record = read_task_record(self._meta_path(task))
                if record is not None:
                    return record
            except (SystemExit, OSError, ValueError):
                pass
            if warn:
                path = self.display_text(str(self.tasks_dir / task / "meta.json"), width=None)
                warn(f"task {self.display_text(task)}'s record could not be read ({path}). Its retry chain ends there")
            return None

        roots = retry_roots([tid, *(a["holds_task"] for a in links)], read)
        held = [a for a in links if roots.get(tid) and roots[a["holds_task"]] == roots[tid]]
        if not held:
            return "", ""
        labels = ", ".join(f"#{a['id']} {self.display_text(a['text'].splitlines()[0], width=None, quote=True)}"
                           for a in held)
        if past:
            return f"{tid}'s merge was held by {labels}; nothing was merged then", ""
        reason = f"{tid}'s merge is held by {labels}; no flag overrides this"
        commands = " · ".join(f'hansa ask --close {a["id"]} "<outcome>"' for a in held)
        return reason, commands

    def ready_news(self) -> None:
        """Tell the open to-dos' askers of the providers they name that became ready (views.ready_news)."""
        from .views import ready_news
        ready_news(self)

    def add_ask(self, text: str, by: str = "", session: dict | None = None,
                why: str = "", holds: bool = False, goal: str = "", task: str = "", holds_task: str = "") -> int:
        """session: the Claude Code session that asked, which hears provider readiness news (hansa/notify.py).
        It records the providers ready then; any other name (one not set up yet too) was not, and a to-do
        naming it may be done once it is (views.ask_note). task: the blocked task or verification hansa opened it
        for (run.open_blocked_todo). holds_task: the work task whose merge waits for the principal."""
        from .views import ready_now
        if not text.strip():
            raise SystemExit("hansa: a to-do needs what the principal must do; an empty one was not recorded")
        children = {}
        if holds_task:
            from .after import latest_retry, retry_children
            if not holds:
                raise SystemExit("hansa: --task goes with --holds; nothing was recorded")
            _, task_record = latest_retry(holds_task, self.merge_task, follow_restored=True)
            if task_record.get("closed") or task_record.get("error") == "closed without merging":
                # Retry saves its child first. A closed parent may still lack the pointer to that child.
                # Only admission needs this listing, outside the lock. Re-read the live attempt before writing.
                children = retry_children(self.tasks())
        ready_then = ready_now(self)
        with self.lock():
            if goal:
                from .goals import goal as find_goal
                find_goal(self, goal, open_only=True)
            if holds_task:
                latest, m = latest_retry(holds_task, self.merge_task, children, follow_restored=True)
                if m.get("kind") == "verify":
                    raise SystemExit(f"hansa: {holds_task} is a verification and cannot be merged; nothing was recorded")
                problem = ("already merged" if m.get("state") == "merged" else
                           "closed without merging" if m.get("error") == "closed without merging" or m.get("closed")
                           else "missing its task record" if not m else "")
                if problem:
                    raise SystemExit(f"hansa: {latest} is {problem}; nothing was recorded")
            try:
                asks = self.asks(strict=True)
            except (OSError, ValueError):
                raise SystemExit(f"hansa: the to-dos' record could not be read ({self.asks_path}); "
                                 "nothing was recorded") from None
            n = max((a["id"] for a in asks), default=0) + 1
            asks.append({"id": n, "text": self.redact(text.strip()), "by": by, "created": now(), "closed": None,
                         "answer": "", "why": self.redact(why.strip()), "holds": holds, "ready_then": ready_then,
                         **({"goal": goal} if goal else {}), **({"task": task} if task else {}),
                         **({"holds_task": holds_task} if holds_task else {}),
                         **({"session": session} if session else {})})
            write_json(self.asks_path, asks)
        self.event("ask", id=n, by=by)
        return n

    def close_ask_as_coordinator(self, n: int, reason: str, by: str = "") -> None:
        """Record the outcome of a to-do (hansa ask --close); the principal answers in conversation.
        Nobody is posted: the coordinator knows."""
        reason = self.redact(reason.strip())
        if not reason:
            raise SystemExit("hansa: give the outcome: hansa ask --close N \"<outcome>\"")
        with self.lock():
            asks = self.asks()
            a = next((a for a in asks if a.get("id") == n), None)
            if not a:
                raise SystemExit(f"hansa: there is no to-do #{n} on this desk (hansa ask lists the open ones)")
            if a.get("closed"):
                raise SystemExit(f"hansa: to-do #{n} is already closed"
                                 + (f" by the coordinator: {a['reason']}" if a.get("closed_by") == "coordinator" else
                                    f": {a['answer']}" if a.get("answer") else "")
                                 + "; nothing changed")
            a.update(closed=now(), answer="", closed_by="coordinator", reason=reason)
            write_json(self.asks_path, asks)
        self.event("ask_closed", id=n, by=by, coordinator=True, reason=reason)

    def read_web_token(self) -> str:
        """Read this desk's private page key without creating or repairing the file."""
        return _read_web_token(self.state_dir / "web-token", require_private=True)

    def web_token(self) -> str:
        f = self.state_dir / "web-token"
        with self.lock():
            try:
                st = os.stat(f)
            except FileNotFoundError:
                st = None
            if st is not None:
                if st.st_uid != _uid():
                    raise SystemExit(f"hansa: the page's key file {f} is not this account's own file, so hansa does "
                                     "not serve the page; remove it and start hansa serve again for a new key")
                if stat.S_IMODE(st.st_mode) & 0o077:
                    os.chmod(f, 0o600)
            token = f.read_text().strip() if f.is_file() else ""
            # The version belongs to the page's explicit bearer authentication protocol.
            if not WEB_TOKEN.fullmatch(token):
                token = "v2_" + _secrets.token_urlsafe(32)
                write_text(f, token, mode=0o600)
            return token


def release_last(desk: Desk) -> dict:
    """Each target's last release that ran to an end, for the page's list of releases without asking:
    {"lane/target": {"state": done|failed|stopped, "ended": time}}; a target never released is absent."""
    from .release import releases
    return {f"{r.get('lane')}/{r['target']}": {"state": r["state"], "ended": r.get("ended") or r.get("asked")}
            for r in releases(desk) if r.get("state") in ("done", "failed", "stopped")}


@_one_look
def public_settings(desk: Desk) -> dict:
    """Settings plus which keys are present, with no key values."""
    from .run import credit_text, model_text
    from .page_messages import provider
    desk.settings()  # finish any legacy upgrade before obtaining the revision
    rev = desk.settings_rev()  # read first: if the file changes meanwhile, a save is refused, never lost
    s = copy.deepcopy(desk.settings())
    mailbox_key = ""
    if not isinstance(s.get("release_mailboxes", False), bool):
        saved = desk._saved_settings()
        if isinstance(saved, dict):
            mailbox_key = mailbox_settings(saved)
    keys = {name: desk.has_key(name) for name, p in s["providers"].items() if p.get("kind") == "compatible"}
    _, not_kept, stops = no_read_parts_shown(s, desk.root)
    # saved entries of what workers may not read that no run applies now (a lane's repository under one, say)
    # lanes on the principal's list of lanes released without asking that are no longer what the list recorded:
    # their releases wait for the yes until the list is saved again
    listed = s.get("releases_without_asking") if isinstance(s.get("releases_without_asking"), list) else []
    # gone: a target no lane has now, which the page shows among the ticks with what it was, to be unticked; a stale
    # entry of a target that another saved entry matches as it is now is left out: that tick counts (lane_listed)
    read = [(x, lane, target, observed, listed_mismatch(s, x, now_as=observed))
            for x in listed if isinstance(x, (str, dict)) for lane, target in [listed_key(x)]
            for observed in [listed_as(s.get("lanes", {}).get(lane), target, s.get("lanes"))]]
    counts = {(lane, target) for x, lane, target, _, why in read if isinstance(x, dict) and not why}
    unmatched = [{"lane": lane, "target": target, "why": why, "why_zh": listed_mismatch(s, x, True, observed),
                  "gone": target not in lane_targets(s.get("lanes", {}).get(lane)),
                  "was": str(x.get("command", x.get("release", ""))) if isinstance(x, dict) else ""}
                 for x, lane, target, observed, why in read if why and (lane, target) not in counts]
    # exceptions of forbidden words the page saved for a lane that no longer has the repository and base branch it
    # had then: the page shows each, with a button to save it again
    from . import alert_push, alert_services, prices, release
    shared, price_problem, skipped = prices.read_table(desk)
    lapsed = release.lapsed_exceptions(s)
    problems = validate(s, desk.root, page=True, mailbox_key=mailbox_key)
    if problem := alert_push.migration_problem(desk):
        problems.append(problem)
    for entry in alert_push.entries(s):
        entry["name"] = desk.redact(entry.get("name", ""))
    return {"settings": s, "settings_defaults": {"cool_minutes": DEFAULT_COOL_MINUTES,
                                               "coordinator_compact": dict(COMPACT_DEFAULTS),
                                               "coordinator_alert": dict(COORDINATOR_ALERT),
                                               **{kind: {k: copy.deepcopy(v) for k, v in e["fields"].items()
                                                         if v is not None} for kind, e in ADAPTER_KINDS.items()}},
            "alert_push": alert_push.public(desk), "alert_push_services": alert_services.public(), "alert_language_saved": "alert_language" in desk._saved_settings(),
            "keys": keys, "problems": problems, "rev": rev,
            "account_prices": shared, "account_prices_skipped": skipped, "account_prices_problem": price_problem,
            "old_codex_providers": [n for n, p in s["providers"].items() if old_codex_provider(p)],
            "provider_credit_messages": {n: provider(credit_text(st), st, n) for n, st in desk.provider_state().items()
                                         if n in s["providers"] and st.get("credit_since")},
            "provider_credit": {n: credit_text(st) for n, st in desk.provider_state().items()
                                if n in s["providers"] and st.get("credit_since")},
            "provider_model_messages": {n: provider(model_text(st["model_unknown"], kind=connected_providers(s)[n].get("kind", "")),
                                                    st, n, kind=connected_providers(s)[n].get("kind", ""))
                                        for n, st in desk.provider_state().items()
                                        if n in s["providers"] and st.get("model_since") and not st.get("credit_since")},
            "deny_skipped": not_kept, "deny_stops": stops, "no_read_stop": stop_text(stops),
            "built_in_no_read": built_in_no_read(),
            **{f"{kind}_suggestion": e["suggestion"](s, desk.root) for kind, e in ADAPTER_KINDS.items()},
            "codex_homes_no_read": codex_homes_no_read(s),
            "release_unmatched": unmatched, "forbidden_except_lapsed": lapsed, "lane_warnings": lane_warnings(s), "release_last": release_last(desk),
            "alert_outside": alert_files((s.get("alert") if isinstance(s.get("alert"), dict) else {}).get("command") or "",
                                         desk.root, fingerprint=False),
            # why no one-time code goes through the alert command now ([] while one may): [English, Chinese]
            "alert_unbound": [x for x in alert_unbound(s, desk.root) if x]}


@_one_look
def codex_suggestion(s: dict, root=None, env=None) -> dict:
    """Draft paths on the server, without reading a login, running Codex or creating its home.
    Keep the program's spelling (including links), and reuse save's refusal and its translated rule.
    Only the program is checked here: a future provider's home is still validated when saved."""
    found = program("codex", env)
    suggestion = {"codex_path": found, "codex_home": os.path.join(account_home(), "codex-home")}
    if found:
        pv = {**CODEX_FIELDS, "codex_path": found, "codex_home": suggestion["codex_home"]}
        problems = [p for p in codex_problems("", pv, s, root) if p.detail["values"]["field"] == "codex_path"]
        if problems:
            suggestion.update(codex_path="", found=found, problem=problems[0].detail)
    return suggestion


@_one_look
def antigravity_suggestion(s: dict, root=None, env=None) -> dict:
    """Draft paths on the server, as codex_suggestion: agy as hansa finds it (HANSA_ANTIGRAVITY_BIN first), and a
    folder for workers under the account's home, without reading a sign-in, running agy or creating the folder. A
    program or folder that saving would refuse is left out ('') with the refusal (problem, home_problem)."""
    found = program("agy", env)
    suggestion = {"antigravity_path": found, "antigravity_home": os.path.join(account_home(), "antigravity-home")}
    pv = {**ANTIGRAVITY_FIELDS, "antigravity_path": found or "/", "antigravity_home": suggestion["antigravity_home"]}
    problems = antigravity_problems("", pv, s, root)
    if found and (refused := [p for p in problems if p.detail["values"]["field"] == "antigravity_path"]):
        suggestion.update(antigravity_path="", found=found, problem=refused[0].detail)
    if refused := [p for p in problems if p.detail["values"]["field"] == "antigravity_home"]:
        suggestion.update(antigravity_home="", home_problem=refused[0].detail)
    return suggestion
