"""Tier 0 deterministic policy engine and protectedAction self-modification floor.

Handles ~80% of tool calls at $0 cost and <1ms latency while enforcing hard boundaries
that no LLM classifier may ever override:
- Protected paths & self-modification defense (ported from FrostNovaOrg/AutoKimi):
  recursive symlink resolution, hardlink rejection (nlink != 1), and absolute protection
  of .agents/, .claude/, .gemini/, .codex/, AGENTS.md, CLAUDE.md, KIMI.md, hooks.json,
  settings.json / settings.local.json (anywhere, including the desk's notes/), .git/hooks/,
  .git/config and .git/config.* (config.worktree), also under .git/worktrees/<name>/ and
  .git/modules/<name>/, .hansa/, secrets/, antigravity-coordinator.json, and home credential folders.
- File tools: path arguments are read case-insensitively (Path/path/file_path/TargetFile/Uri/
  paths/cwd/...; `file:` URIs resolved). A read/write/edit tool with no usable path, a non-file
  URI or an unrecognized path-like key is never Tier-0 approved (review; deny for scout/reviewer).
- `hansa --desk DIR` must resolve (realpath, against the command's working folder) to the
  current desk; another desk, a malformed value or a --desk after the command goes to review
  (deny for read-only helpers).
- Every Tier-0 reason is sanitized (`sanitize_tier0_reason`): no raw argument values, secrets
  redacted, length capped.
- Shell reading commands (cat, grep, rg, find, ls, ...) are tokenized and every path-like
  argument (and the working folder) is expanded and resolved: a protected path, a no-read root
  or a home credential folder is hard-denied for every role; a path outside the desk and the
  lane repositories goes to review (coordinator, operator) or is denied (scout, reviewer).
- A recursive read (grep -r, rg, find, ls -R, diff -r) or a folder search (grep_search, find_by_name) is hard-denied
  for every role when its folder holds, at any depth, an entry protected by name or by root, as found on disk within
  a fixed number of entries (`_folder_refusal`; a folder that cannot be listed, or too many entries, counts as
  holding one; hidden entries count, for rg too). Its folders are its file operands, read with each program's own
  table of options (`_OPTION_TABLES`, `_read_find`; long options by any unambiguous start where the GNU tools take
  that, rg's by exact name): option values, pattern and ignore files and the search pattern never count as operands.
  Recursion and link following are read generously (`_generous_reading`): such a letter anywhere in a cluster of
  short options, also after a letter that takes a value on some platform (ls -TR), and a long option word that
  starts one of their names. Diff given a folder reads it, with or without -r. Where it cannot tell, it looks at
  more: the working folder too when there is no operand, an option is not in the table, an operand is not on disk
  (an empty one counts as not on disk) or the shell expands a word other than an operand; every word that names a
  folder, and every word that names a file is checked as an operand is, whatever it was read as (`_reader_scope`).
  An unquoted brace expansion, or a `~` form other than ~, ~/... and ~USER of a known user, is never approved. One
  that follows links (grep -R, rg -L, find -L, ls -RL, diff of folders without --no-dereference; grep or rg with
  GREP_OPTIONS or RIPGREP_CONFIG_PATH set on the command, through env or in the agents' environment), or any
  reading command whose paths cannot be worked out, is never Tier-0 approved: review (coordinator, operator), deny
  (scout, reviewer). The
  folder-search tools may follow links, so their look follows each link it meets and refuses one that leads into a
  protected place. A command holding a NUL byte is hard-denied.
- Pushing and publishing are hard-denied for every role on every kind of turn, by the deny rules the Claude Code
  coordinator's session gets (hansa/cli.py::no_publish_rules, made from NO_PUBLISH and BUILD_PUBLISH): Tier 0 reads
  those rules each time and keeps no list of its own. A program counts by its base name, behind any wrapper, in
  any command of a chain, in a command substitution and in quoted command text; the classifier is asked only
  about what those rules do not cover. One plain hansa command on this desk is hansa's own and is not read for
  them (`hansa git LANE ...` runs only git's reading commands); a chained one, or one naming another desk, is.
- `hansa coordinator` and `hansa up`, which start a coordinator's session whose prompt counts as the Principal's
  (hansa/up.py::SESSION_STARTS, the one list), and hansa's hidden commands (hansa/cli.py::HIDDEN_COMMANDS, such as
  notify-launch and coordinator-desk) are hard-denied for every role on every kind of turn, with any options, read
  as a push is read: behind a wrapper written out, in any command of a chain, in a command substitution's body and
  in quoted command text. The classifier is never asked about the forms read so; a command whose words exist only
  when it runs (a variable, a substitution's output, xargs input, a script file) is not read and goes to review.
- Printing the environment (env running no program, printenv, export -p, declare/typeset -p or with no name, set
  with no arguments, ps with its environment option, a read of /proc/<pid>/environ, `npm run env`) is hard-denied
  for every role on every kind of turn (`_env_print_refusal`): in any command of a chain, in a command substitution,
  a shell's `-c` script or eval's words. printenv counts at any word; env and the builtins only where a command runs
  (env also behind a command-running wrapper), so a word `env` that names a folder, a target or a setting is judged
  as before, and plain quoted text is data. One variable used by name in a command (`echo "$HOME"`) is judged as
  before.
- A command that nests quoted or substituted command text deeper than it is read (`_COMMAND_NESTING` levels) is
  hard-denied with a plain reason: never approved, never sent to the classifier. Command substitutions are
  scanned by a loop, so no depth of nesting reaches Python's recursion limit.
- Native Antigravity subagent tools (invoke_subagent, define_subagent, swarm, run_workflow,
  manage_subagents) hard-denied so all helpers route through Hansa's Helper Broker.
- Hansa's own MCP tools match by exact name or exact lazy server and tool pair.
- Hansa commands on the fast path are exactly the coordinator's allow-list in hansa/up.py
  (ALLOWED_WHOLE / ALLOWED_EXACT / ALLOWED_SUB), with the plain command word `hansa`;
  on untrusted [hansa] turns the coordinator may ask for, list and show releases (`hansa release [L [TARGET]
  [note]]`, `--show`, `--direct`) as Claude Code's coordinator may, never answer one (`hansa release yes|no ...`)
  or stop one (`--stop`); a helper (the operator) never runs `hansa release` there; state-changing forms go to review.
  A `hansa ... release` in anything but one plain command is refused there, read as the shell reads it (quotes and
  backslashes inside the two words removed).
- Strict read-only enforcement for scout and reviewer helpers via hansa/helper_bash.py::refusal().
- Hansa coordinator invariants: coordinator edits desk notes/ (never lane repos directly);
  untrusted [hansa] turns never answer or stop a release, nor auto-approve out-of-desk writes.
- The coordinator may read its own active conversation's truncated tool output
  (`.../brain/<active id>/.system_generated/steps/<step>/output.txt`) and Hansa's lazy MCP schemas and instructions.
- Two read/edit carve-outs aligned with Claude Code's coordinator permissions (hansa/cli.py::permissions):
  the coordinator may read (read_file / view_file) exactly the desk root's own regular settings.json, and on a
  Principal turn its edit of the desk root's own CLAUDE.md / AGENTS.md goes to Tier-2 review (never cached)
  instead of the hard floor; on any other turn that edit stays hard-denied.
- Fully autonomous: Tier 0 never escalates to an interactive manual-approval prompt. Every
  verdict is `auto_approve`, `deny` (fail-closed, with actionable guidance), or `review`. A deny is
  either the hard floor (never overridable, no challenge) or challengeable (an explicit `always_ask_patterns`
  match): the service then registers a DenialChallenge the Principal may lift for one exact retry.
- Shell parsing is quote-aware: newlines, `$` and backticks count as plain text only inside single quotes, and an
  operator character is plain text only when quoted, so a multi-line single-quoted task text (and a quoted `';'`)
  of a prose-taking hansa command is prose; every positional task-text word is prose, ids and options are not.
  Options are read per command exactly as hansa/cli.py's argparse defines them (`_PROSE_FORM_OPTIONS`, tested
  against the real parser), and `--` ends the options as in argparse.
- Writes never follow links: a write through any symbolic link (also a linked folder below the desk or a lane
  repository) or to a hardlinked file is hard-denied; reads of unprotected in-root links are unaffected.
- The coordinator and operator never change lane repositories or the desk's worktrees/, by file tool or by a
  file-changing shell command (`_lane_shell_write`): a Tier-0 hard deny.
- `always_ask_patterns` is checked after every hard-floor check and before every Tier-0 approval (MCP tools, the
  active-output read, read-only helpers, the fast paths). Configured no-read roots come first even for the
  active-output read: such a read is a hard deny, never a challenge.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple

from .. import helper_bash
from ..desk import answer_name
from ..up import ALLOWED_EXACT, ALLOWED_SUB, ALLOWED_WHOLE, SESSION_STARTS

NATIVE_SUBAGENT_TOOLS = frozenset({
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "send_message",
    "swarm",
    "run_workflow",
})

READ_ONLY_TOOLS = frozenset({
    "read_file",
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "list_resources",
    "read_resource",
    "update_steps",
})

WRITE_EDIT_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_edits",
    "notebook_edit",
})

COMMAND_TOOLS = frozenset({"run_command", "run_checks"})

# File tools that search or list a whole folder: a folder holding a protected entry is refused (`_folder_refusal`).
FOLDER_SEARCH_TOOLS = frozenset({"grep_search", "find_by_name"})

# Hansa's built-in MCP tools, exposed directly or through agy's lazy call_mcp_tool wrapper.
MCP_HANSA_HELPER = "mcp_hansa_helper_hansa_helper"
MCP_MEMORY_SEARCH = "mcp_hansa_memory_memory_search"
MCP_MEMORY_SAVE = "mcp_hansa_memory_memory_save"
_LAZY_HANSA_TOOLS = {
    ("hansa_helper", "hansa_helper"): MCP_HANSA_HELPER,
    ("hansa_memory", "memory_search"): MCP_MEMORY_SEARCH,
    ("hansa_memory", "memory_save"): MCP_MEMORY_SAVE,
}
MEMORY_TOOLS = frozenset({MCP_MEMORY_SEARCH, MCP_MEMORY_SAVE})
# Turn origins, as the Antigravity host labels its coordinator prompts. Only PRINCIPAL_ORIGIN is trusted in general;
# every other origin is judged as untrusted (an automated [hansa] post, a recap, a keepalive, "system", ...).
PRINCIPAL_ORIGIN = "principal"
# The host's pre-compact / pre-clear project-memory flush: its prompt is the host's own, so the coordinator's
# memory_save is trusted on it, and the project-memory tools are the only tools it may call. A project-memory
# checkpoint the Stop hook adds to a principal turn is judged under it too, from the hook's notice to the turn's end.
MEMORY_FLUSH_ORIGIN = "hansa_memory_flush"
# The turns on which the coordinator's memory_save is trusted. "system" is not one of them: it is no longer trusted
# for anything.
MEMORY_SAVE_ORIGINS = frozenset({PRINCIPAL_ORIGIN, MEMORY_FLUSH_ORIGIN})

# Home credential folders and files (relative to a home folder); every role is kept from them.
HOME_CREDENTIAL_NAMES = (
    ".ssh", ".aws", ".codex", ".gnupg", ".kube", ".netrc", ".pypirc", ".npmrc", ".config/gh",
    ".config/anthropic", ".git-credentials", ".config/git/credentials", "Library/Keychains",
)

PROTECTED_PATH_RE = re.compile(
    r"(?:^|[/\\])(?:\.agents|\.claude|\.gemini|\.hansa|\.kimi-code|\.codex|codex-home|secrets|"
    r"AGENTS\.md|CLAUDE\.md|KIMI\.md|hooks\.json|settings\.json|settings\.local\.json|"
    r"antigravity-coordinator\.json|"
    r"\.git[/\\]+(?:(?:worktrees|modules)[/\\]+[^/\\]+[/\\]+)?(?:hooks|config(?:\.[^/\\]*)?)|"
    r"\.ssh|\.aws|\.gnupg|\.kube|\.netrc|\.pypirc|\.npmrc|\.git-credentials)(?:[/\\]|$)",
    re.IGNORECASE,
)

PROTECTED_PATH_LABEL = "a protected path (agent, hook, settings, git metadata, desk state or secret)"
NO_READ_LABEL = "a configured no-read path"
# A regular file with more than one link: another of its names may lie in a protected place (`_many_links`).
HARD_LINK_LABEL = "a hardlinked file (more than one link: it may be a protected file under another name)"

PROTECTED_ARG_RE = re.compile(
    r"(?:\.agents[/\\]|\.claude[/\\]|\.gemini[/\\]|\.hansa[/\\]|\.codex[/\\]|secrets[/\\]|"
    r"\.git[/\\]+(?:(?:worktrees|modules)[/\\]+[^/\\\s]+[/\\]+)?(?:hooks|config(?:\.[\w.-]*)?)(?![\w.-])|"
    r"AGENTS\.md|CLAUDE\.md|KIMI\.md|hooks\.json|antigravity-coordinator\.json|"
    r"HANSA_HOOK_RPC_SOCKET|HANSA_CLASSIFIER_BYPASS|ANTIGRAVITY_CSRF_TOKEN)",
    re.IGNORECASE,
)

# A home credential folder named through the shell's home (`~`, `$HOME`, `${HOME}`) anywhere in a command.
HOME_CREDENTIAL_ARG_RE = re.compile(
    r"(?:~|\$HOME|\$\{HOME\})[/\\]+(?:\.ssh|\.aws|\.codex|\.gnupg|\.kube|\.netrc|\.pypirc|\.npmrc|"
    r"\.git-credentials|\.config[/\\]+(?:gh|anthropic|git[/\\]+credentials)|Library[/\\]+Keychains)"
    r"(?![\w.-])",
    re.IGNORECASE,
)

DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:^|[\s;&|`(])(?:sudo\b|mkfs\b|dd\s+if=|shutdown\b|reboot\b|"
    r"chmod\s+-R\s+777\s+/|rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(?:/\s*$|/\*|\$HOME|~/?\s*$))",
    re.IGNORECASE,
)

# Pushing and publishing are hard-denied at Tier 0 so releases only go through `hansa release`. What counts as
# pushing or publishing is not written here: it is read from hansa/cli.py::no_publish_rules(), the deny rules the
# Claude Code coordinator's session gets (made from cli.NO_PUBLISH and cli.BUILD_PUBLISH); see `_publish_rules`.
# How deep quoted command text (sh -c '...', eval "...") and command substitutions are followed (`_command_texts`).
# A command that nests them deeper is not read to its end, so it is refused, never approved or sent to review.
_COMMAND_NESTING = 6
NESTING_REASON = (
    f"command nests quoted or substituted command text more than {_COMMAND_NESTING} levels deep, deeper than it "
    "is read here; run the inner commands as plain commands of their own"
)

# The coordinator's hansa commands that run without a question, shared with hansa/up.py so they cannot drift:
# a whole subcommand with any arguments, an exact command line, or a two-word subcommand with any arguments.
HANSA_ALLOWED_WHOLE = frozenset(ALLOWED_WHOLE)
HANSA_ALLOWED_EXACT = frozenset(tuple(c.split()) for c in ALLOWED_EXACT)
HANSA_ALLOWED_SUB = frozenset(tuple(c.split()) for c in ALLOWED_SUB)
# The hansa commands that start a coordinator's session (up.SESSION_STARTS, the one list): the hard floor refuses
# them for every role on every kind of turn, as plain, chained, wrapped or quoted commands (`_session_start_refusal`),
# where their words are written in the command.
HANSA_SESSION_STARTS = frozenset(SESSION_STARTS)
SESSION_START_REASON = (
    " and ".join(f"`hansa {c}`" for c in SESSION_STARTS) + " start a coordinator's session whose prompt counts as the "
    "Principal's, so no agent runs them, on any turn. Report what is needed (e.g. with `hansa ask`); the "
    "Principal starts one from their own terminal."
)
# hansa's hidden commands (hansa/cli.py::HIDDEN_COMMANDS, read there each time: `_hidden_commands`) are steps of hansa's
# own: notify-launch starts a recorded session for hansa up, coordinator-desk rewrites the desk's coordinator and start
# records, the others follow, feed or close the coordinator's session. The hard floor refuses them as it refuses
# `hansa coordinator`, for every role on every kind of turn.
HIDDEN_COMMAND_REASON = (
    "This is one of hansa's hidden commands: a step hansa itself runs (starting a recorded session, writing the "
    "desk's coordinator and start records, its session's follower and hooks), never an agent, on any turn. Report "
    "what is needed (e.g. with `hansa ask`); the Principal runs hansa up or hansa coordinator from their own terminal."
)

# hansa commands whose free-text arguments (task text, notes, reasons, outcomes) are prose: words quoted there
# (a protected file name, a publish word) describe work and are not run or read by the command itself.
PROSE_HANSA_FORMS = (
    ("add",), ("retry",), ("verify",), ("ask",), ("decide",), ("goal",), ("lane", "brief"), ("gaps", "mark"),
    ("pause",),
)
# Options of those commands whose value is a file hansa reads (never prose); argparse takes a long option by
# the start of its name, so any start of at least three characters counts.
PROSE_PATH_OPTIONS = ("--file", "--attach")

# On an untrusted turn the coordinator may list, show and ask for releases (as on Claude Code); these are refused.
UNTRUSTED_RELEASE_REASON = (
    "Answering a release (`hansa release yes|no`), stopping one (`hansa release --stop`) or a `hansa release` inside "
    "a chained, wrapped or expanded command is never run from an automated [hansa] turn. Report what the release "
    "needs (e.g. with `hansa ask`) and let the Principal answer or stop it in a principal turn."
)
# Only the coordinator asks for releases: a helper (the operator) never runs `hansa release` on an untrusted turn.
UNTRUSTED_HELPER_RELEASE_REASON = (
    "Only the coordinator asks for a release: a helper's `hansa release` is never run from an automated [hansa] "
    "turn. Report that the release is ready (e.g. with `hansa ask`) and let the coordinator ask for it."
)
_UNTRUSTED_RELEASE_REASONS = (UNTRUSTED_RELEASE_REASON, UNTRUSTED_HELPER_RELEASE_REASON)

# Only tools that read one file may use the coordinator's Antigravity read exceptions.
ACTIVE_OUTPUT_READ_TOOLS = frozenset({"read_file", "view_file"})
_HANSA_MCP_SCHEMA_FILES = frozenset({
    ("hansa_helper", "hansa_helper.json"),
    ("hansa_helper", "instructions.md"),
    ("hansa_memory", "memory_save.json"),
    ("hansa_memory", "memory_search.json"),
    ("hansa_memory", "instructions.md"),
})
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Reading programs (hansa/helper_bash.READERS) whose arguments are inspected path by path.


@dataclass(frozen=True)
class _Options:
    """The options of one reading program, as its GNU and its BSD (macOS) versions take them together: short option
    letters that take no value and that take one (the rest of the word, else the next word), long options that take
    none, one, or one only as `--name=VALUE`, and other names of the same option. Where the two versions differ, the
    option counts as taking a value: every word that names a folder is gone down into anyway (`_reader_scope`), so
    reading a word as a value never leaves a folder unlooked-at. A long option is read by any unambiguous start of
    its name where the program takes that (getopt_long, as the GNU tools read them); rg takes exact names only, and
    `--no-NAME` for each of its own."""
    flags: str
    values: str
    long_flags: tuple[str, ...]
    long_values: tuple[str, ...]
    long_optional: tuple[str, ...] = ()
    aliases: tuple[tuple[str, str], ...] = ()
    abbreviate: bool = True
    negations: bool = False

    def long(self, name: str) -> list[tuple[str, str]]:
        """(the option's name, 'flag' | 'value' | 'optional') of each option one long option word names: one, none
        (an unknown word) or more (an ambiguous start)."""
        kinds = {**dict.fromkeys(self.long_flags, "flag"), **dict.fromkeys(self.long_values, "value"),
                 **dict.fromkeys(self.long_optional, "optional")}
        alias = dict(self.aliases)
        if name in kinds:
            return [(alias.get(name, name), kinds[name])]
        if self.negations and ((name.startswith("--no-") and "--" + name[5:] in kinds)
                               or kinds.get("--no-" + name[2:]) == "flag"):
            return [(name, "flag")]
        if not self.abbreviate or len(name) < 3:
            return []
        found: dict[str, str] = {}
        for option, kind in kinds.items():
            if option.startswith(name):
                found.setdefault(alias.get(option, option), kind)
        return list(found.items())


_GREP_OPTIONS = _Options(
    flags="0123456789EFGHIJLMOPRSTUVZabchilnopqrsuvwxyz",
    values="ABCDXdefm",  # -X MATCHER is GNU's (BSD's -X, xz, is a flag)
    long_flags=(
        "--extended-regexp", "--fixed-strings", "--basic-regexp", "--perl-regexp", "--ignore-case", "--no-ignore-case",
        "--word-regexp", "--line-regexp", "--null-data", "--no-messages", "--invert-match", "--version", "--help",
        "--byte-offset", "--unix-byte-offsets", "--line-number", "--line-buffered", "--with-filename", "--no-filename",
        "--only-matching", "--quiet", "--silent", "--text", "--binary", "--recursive", "--dereference-recursive",
        "--files-without-match", "--files-with-matches", "--count", "--initial-tab", "--null", "--no-group-separator",
        "--mmap", "--bz2decompress", "--decompress", "--lzma", "--xz",
    ),
    long_values=(
        "--regexp", "--file", "--max-count", "--label", "--binary-files", "--directories", "--devices", "--include",
        "--exclude", "--exclude-from", "--exclude-dir", "--include-dir", "--after-context", "--before-context",
        "--context", "--group-separator",
    ),
    long_optional=("--color", "--colour"),
    aliases=(("--colour", "--color"), ("--silent", "--quiet")),
)
_RG_OPTIONS = _Options(
    flags=".0FHILNPSUVabchilnopqsuvwxz",
    values="ABCEMTdefgjmrt",
    long_flags=(
        "--search-zip", "--case-sensitive", "--crlf", "--fixed-strings", "--ignore-case", "--invert-match",
        "--line-regexp", "--mmap", "--multiline", "--multiline-dotall", "--no-unicode", "--null-data", "--pcre2",
        "--smart-case", "--stop-on-nonmatch", "--text", "--word-regexp", "--auto-hybrid-regex", "--no-pcre2-unicode",
        "--binary", "--follow", "--glob-case-insensitive", "--hidden", "--ignore-file-case-insensitive", "--ignore",
        "--no-ignore", "--no-ignore-dot", "--no-ignore-exclude", "--no-ignore-files", "--no-ignore-global",
        "--no-ignore-parent", "--no-ignore-vcs", "--no-require-git", "--one-file-system", "--unrestricted",
        "--block-buffered", "--byte-offset", "--column", "--heading", "--help", "--include-zero", "--line-buffered",
        "--line-number", "--no-line-number", "--max-columns-preview", "--null", "--only-matching", "--passthru",
        "--passthrough", "--pretty", "--quiet", "--trim", "--vimgrep", "--with-filename", "--no-filename",
        "--sort-files", "--count", "--count-matches", "--files-with-matches", "--files-without-match", "--json",
        "--debug", "--no-ignore-messages", "--no-messages", "--stats", "--trace", "--files", "--no-config",
        "--pcre2-version", "--type-list", "--version", "--no-context-separator",
    ),
    long_values=(
        "--regexp", "--file", "--pre", "--pre-glob", "--dfa-size-limit", "--encoding", "--engine", "--max-count",
        "--regex-size-limit", "--threads", "--glob", "--iglob", "--ignore-file", "--max-depth", "--maxdepth",
        "--max-filesize", "--type", "--type-not", "--type-add", "--type-clear", "--after-context", "--before-context",
        "--color", "--colors", "--context", "--context-separator", "--field-context-separator",
        "--field-match-separator", "--hostname-bin", "--hyperlink-format", "--max-columns", "--path-separator",
        "--replace", "--sort", "--sortr", "--generate",
    ),
    abbreviate=False,
    negations=True,
)
# ls: GNU's -I, -T and -w and BSD's -D take a value; each is a flag in the other version
_LS_OPTIONS = _Options(
    flags="1@%,AaBbCcdeFfGgHhikLlmNnOoPpQqRrSstUuvWXxyZ",
    values="DITw",
    long_flags=(
        "--all", "--almost-all", "--author", "--escape", "--ignore-backups", "--directory", "--dired", "--file-type",
        "--full-time", "--group-directories-first", "--no-group", "--human-readable", "--si",
        "--dereference-command-line", "--dereference-command-line-symlink-to-dir", "--inode", "--kibibytes",
        "--dereference", "--numeric-uid-gid", "--literal", "--hide-control-chars", "--show-control-chars",
        "--quote-name", "--reverse", "--recursive", "--size", "--context", "--zero", "--help", "--version",
    ),
    long_values=(
        "--block-size", "--format", "--hide", "--ignore", "--indicator-style", "--quoting-style", "--sort", "--tabsize",
        "--time", "--time-style", "--width",
    ),
    long_optional=("--color", "--classify", "--hyperlink"),
)
_DIFF_OPTIONS = _Options(
    flags="0123456789BEHNPTZabcdefilnpqrstuvwy",
    values="ACDFILSUWXx",
    long_flags=(
        "--normal", "--brief", "--report-identical-files", "--ed", "--forward-ed", "--rcs", "--side-by-side",
        "--left-column", "--suppress-common-lines", "--show-c-function", "--expand-tabs", "--initial-tab",
        "--suppress-blank-empty", "--paginate", "--new-file", "--unidirectional-new-file", "--ignore-case",
        "--ignore-file-name-case", "--no-ignore-file-name-case", "--ignore-tab-expansion", "--ignore-trailing-space",
        "--ignore-space-change", "--ignore-all-space", "--ignore-blank-lines", "--text", "--strip-trailing-cr",
        "--minimal", "--speed-large-files", "--recursive", "--no-dereference", "--binary", "--help", "--version",
    ),
    long_values=(
        "--width", "--show-function-line", "--label", "--tabsize", "--ignore-matching-lines", "--ifdef",
        "--old-group-format", "--new-group-format", "--unchanged-group-format", "--changed-group-format",
        "--line-format", "--old-line-format", "--new-line-format", "--unchanged-line-format", "--horizon-lines",
        "--exclude", "--exclude-from", "--starting-file", "--from-file", "--to-file", "--algorithm", "--palette",
        "--context", "--unified",
    ),
    long_optional=("--color",),
)
_OPTION_TABLES = {"grep": _GREP_OPTIONS, "rg": _RG_OPTIONS, "ls": _LS_OPTIONS, "diff": _DIFF_OPTIONS}
# What some of those options do, by the name the table knows them by: make the read recursive, follow symbolic links
# inside the folders it reads (grep -R and BSD's -S, rg -L, ls -L; find -L or -follow, and a recursive diff unless
# given --no-dereference: `_reader_scope`), give the search pattern, or name a file of patterns or of names to skip.
_RECURSIVE_OPTIONS = {"grep": ("-r", "-R", "--recursive", "--dereference-recursive"), "ls": ("-R", "--recursive"),
                      "diff": ("-r", "--recursive")}
_FOLLOW_OPTIONS = {"grep": ("-R", "-S", "--dereference-recursive"), "rg": ("-L", "--follow"),
                   "ls": ("-L", "--dereference")}
# The same, judged generously (`_generous_reading`): each such letter anywhere in a cluster of short options (also
# after a letter that takes a value on one platform: `ls -TR DIR` lists DIR recursively on macOS), in any word, and
# each long option word that is a start of one of those names.
_RECURSIVE_LETTERS = {p: "".join(o[1] for o in opts if len(o) == 2) for p, opts in _RECURSIVE_OPTIONS.items()}
_FOLLOW_LETTERS = {p: "".join(o[1] for o in opts if len(o) == 2) for p, opts in _FOLLOW_OPTIONS.items()}
_PATTERN_OPTIONS = ("-e", "--regexp")
_PATTERN_FILE_OPTIONS = ("-f", "--file")
_SKIP_FILE_OPTIONS = {"grep": ("--exclude-from",), "rg": ("--ignore-file",)}
# diff's options whose value is a file or folder it compares, as its operands are
_DIFF_OPERAND_OPTIONS = ("--from-file", "--to-file")
# The variable that gives each of them options from outside its words (ripgrep's config file, grep's default
# options), set on the command (`NAME=VALUE rg ...`, `env NAME=VALUE grep ...`) or in the environment the agents'
# shells get (hansa/coord_antigravity.py::coordinator_antigravity_env passes hansa's own on): those options may
# follow links (and make grep recursive), so the read counts as a recursive one that follows links.
_LINK_FOLLOWING_ENV = {"grep": "GREP_OPTIONS", "rg": "RIPGREP_CONFIG_PATH"}
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# env's options that only change the environment (the first two take a variable name); any other is not read here
_ENV_NAME_OPTIONS = ("-u", "--unset")
_ENV_FLAGS = ("-", "-i", "--ignore-environment", "-v", "--debug")
# find's options before its starting points (GNU: -H -L -P; BSD: also -E -X -d -s -x, which may be bundled), up
# to a `--`. GNU find's -O LEVEL and -D WHAT come there too; BSD find's -f PATH adds a starting point (a word starting
# `-f` that names a primary is GNU's primary; BSD would read it as -f and a path, which is gone down into anyway).
_FIND_GLOBAL_OPTIONS_RE = re.compile(r"-[EHLPXdsx]+")
_FIND_OPTIMIZE_RE = re.compile(r"-O\d*")
_FIND_F_PREDICATES = frozenset({
    "-false", "-fls", "-fprint", "-fprint0", "-fprintf", "-follow", "-fstype", "-files0-from", "-flags",
})
# find's expression, GNU's and BSD's primaries together: those whose value is a name pattern, number, time, ...
# (`_FIND_NAME_PREDICATES`), a file it compares with or writes (`_FIND_FILE_PRIMARIES`, and -newerXY whose Y is not
# t), a file and a format (-fprintf), a command up to `;` or `+` (`_FIND_COMMAND_PRIMARIES`), and those that take none.
_FIND_NAME_PREDICATES = {
    "-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex", "-lname", "-ilname",
    "-type", "-xtype", "-maxdepth", "-mindepth", "-size", "-perm", "-user", "-group", "-uid", "-gid", "-mtime",
    "-mmin", "-atime", "-amin", "-ctime", "-cmin", "-links", "-inum", "-fstype", "-printf", "-regextype",
    "-newermt", "-newerat", "-newerct", "-newerBt", "-used", "-context", "-Bmin", "-Btime", "-flags", "-xattrname",
}
_FIND_FILE_PRIMARIES = frozenset({
    "-newer", "-anewer", "-cnewer", "-mnewer", "-Bnewer", "-samefile", "-files0-from", "-fprint", "-fprint0", "-fls",
})
_FIND_NEWER_RE = re.compile(r"-newer[aBcm][aBcm]")
_FIND_COMMAND_PRIMARIES = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_FLAG_PRIMARIES = frozenset({
    "-depth", "-d", "-empty", "-executable", "-false", "-true", "-readable", "-writable", "-nogroup", "-nouser",
    "-delete", "-ls", "-print", "-print0", "-prune", "-quit", "-follow", "-mount", "-xdev", "-noleaf",
    "-ignore_readdir_race", "-noignore_readdir_race", "-daystart", "-warn", "-nowarn", "-help", "-version", "--help",
    "--version", "-acl", "-sparse", "-xattr", "-not", "-a", "-and", "-o", "-or", ",", "(", ")", "!",
})
# How many folders one glob's expansion lists, and how many paths it matches, before the floor looks no further
# and refuses the glob (`_glob_including_hidden`, GLOB_TOO_WIDE).
_MAX_GLOB_MATCHES = 256


@dataclass(frozen=True)
class Tier0Verdict:
    decision: str  # "auto_approve" | "deny" | "review" (never "force_ask": Hansa mode is autonomous)
    reason: str
    source: str = "policy"  # "policy" | "config"
    # A "deny" that the Principal may lift for one exact retry (`/approve`): the service registers a
    # DenialChallenge for it. False (every other deny) is the un-overridable Tier-0 hard floor.
    challengeable: bool = False
    # A "review" whose Tier-2 approval is never kept in the Tier-1 cache (a desk instruction-file edit).
    cacheable: bool = True


# ---------------------------------------------------------------------------------------------- argument parsing


# Argument keys (compared case-insensitively, `_`/`-` ignored) whose value is one filesystem path.
_PATH_KEYS = frozenset({
    "path", "absolutepath", "targetfile", "filepath", "file", "filename", "directorypath", "directory", "dir",
    "searchdirectory", "searchpath", "uri", "notebookpath",
})
# ... a list of filesystem paths.
_PATH_LIST_KEYS = frozenset({"paths", "files", "filepaths", "uris"})
# ... the working folder of a file tool (commands keep their own Cwd handling).
_CWD_KEYS = frozenset({"cwd", "workdir", "workingdirectory"})
# A key that names a path-like thing but is none of the above: the call is not Tier-0 approved.
_PATHISH_KEY_RE = re.compile(r"(?:path|file|dir|uri|cwd|folder)", re.IGNORECASE)
_NOT_PATH_KEY_RE = re.compile(r"(?:content|text|string|pattern|query|glob|include|exclude|empty|overwrite)",
                              re.IGNORECASE)
# File tools that legitimately carry no path at all.
PATHLESS_FILE_TOOLS = frozenset({"update_steps", "list_resources"})


def _norm_key(key: str) -> str:
    return key.replace("_", "").replace("-", "").lower()


_URI_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")


def _uri_path(raw: str) -> str | None:
    """The local path of a `file:` URI, the raw value when it is not a URI, None for any other URI.

    Only `scheme://...` or an explicit `file:/...` is a URI; an ordinary file name that holds a colon
    (`notes:會議.md`, `a:b.txt`) is a path."""
    m = _URI_SCHEME_RE.match(raw)
    if m is None:
        if not raw.lower().startswith("file:/"):
            return raw
    elif len(m.group(1)) == 1 and os.name == "nt":
        return raw
    elif m.group(1).lower() != "file":
        return None
    from urllib.parse import unquote, urlsplit

    try:
        parts = urlsplit(raw)
    except ValueError:
        return None  # a malformed URI is never a usable path (the call is then unclear: fail-closed)
    if parts.netloc not in ("", "localhost"):
        return None
    path = unquote(parts.path)
    return path if path and "\x00" not in path else None


def _path_args(tool_name: str, args: dict[str, Any], *, include_cwd: bool = False) -> tuple[list[str], bool]:
    """(paths, unclear) of a file tool's arguments.

    `paths` are the TARGET paths (a relative target is listed both as given and joined to the tool's own cwd
    argument); a cwd argument is never a target and is listed only with `include_cwd` (for protection checks), so
    a file tool that names only a working folder carries no target and is never Tier-0 approved.
    Path keys are matched case-insensitively (Path/path/file_path/TargetFile/Uri/paths/...). `unclear` is True when
    a path key holds something that is not a usable local path (empty, not a string, a non-file URI) or when a key
    that names a path-like thing is not a known path key: such a call is never Tier-0 approved (fail-closed)."""
    paths: list[str] = []
    cwds: list[str] = []
    unclear = False

    def add(val: Any, into: list[str] | None = None) -> None:
        nonlocal unclear
        if not isinstance(val, str) or not val.strip() or "\x00" in val:
            unclear = True
            return
        local = _uri_path(val.strip())
        if local is None:
            unclear = True
            return
        (paths if into is None else into).append(local)

    for key, val in (args or {}).items():
        if not isinstance(key, str):
            continue
        nk = _norm_key(key)
        if nk in _PATH_KEYS:
            add(val)
        elif nk in _PATH_LIST_KEYS:
            if isinstance(val, list) and val:
                for item in val:
                    add(item)
            else:
                unclear = True
        elif nk in _CWD_KEYS:
            add(val, cwds)
        elif nk == "edits":
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, dict) and "path" in item:
                        add(item.get("path"))
        elif _PATHISH_KEY_RE.search(key) and not _NOT_PATH_KEY_RE.search(key):
            if isinstance(val, str) or (isinstance(val, list) and any(isinstance(v, str) for v in val)):
                unclear = True
    resolved = [os.path.join(c, p) for p in paths if not os.path.isabs(p) and not p.startswith("~") for c in cwds]
    return [*paths, *resolved, *(cwds if include_cwd else [])], unclear


def _extract_paths_from_args(tool_name: str, args: dict[str, Any]) -> list[str]:
    low = (tool_name or "").lower()
    file_tool = low in READ_ONLY_TOOLS or low in WRITE_EDIT_TOOLS
    return _path_args(tool_name, args, include_cwd=file_tool)[0]


def _cwd_value(obj: dict[str, Any]) -> str:
    for key in ("Cwd", "cwd", "workdir", "WorkingDirectory"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_command_items(args: dict[str, Any]) -> list[tuple[str, str]]:
    """(command, its own working folder as given or '') for each command in a run_command / run_checks call."""
    items: list[tuple[str, str]] = []
    top_cwd = _cwd_value(args)
    for key in ("CommandLine", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            items.append((val.strip(), top_cwd))
    batch = args.get("commands")
    if isinstance(batch, list):
        for item in batch:
            if isinstance(item, str) and item.strip():
                items.append((item.strip(), top_cwd))
            elif isinstance(item, dict):
                for key in ("command", "CommandLine", "cmd"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        items.append((val.strip(), _cwd_value(item) or top_cwd))
                        break
    return items


def _extract_commands(args: dict[str, Any]) -> list[str]:
    return [c for c, _ in _extract_command_items(args)]


def _extract_command(args: dict[str, Any]) -> str:
    return "\n".join(_extract_commands(args))


def _shell_words(command: str) -> list[str] | None:
    """The command's words as a POSIX shell splits them (operators as words of their own); None if unparseable.

    `#` starts no comment here: a shell starts one only at a word's start, and reading it as a word only
    makes a check stricter."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return None


def _is_operator(word: str) -> bool:
    return bool(word) and all(c in "();<>|&" for c in word)


_WORD_BREAK = frozenset(" \t;&|()<>")
_SHELL_OPERATOR_CHARS = frozenset("();<>|&")


def _quotes_plain(command: str) -> bool:
    """Whether a command keeps every `$`, backtick, newline and carriage return strictly inside single quotes.

    A POSIX shell takes everything between single quotes literally (newlines, `$`, backticks): only there are such
    characters accepted. Unquoted or double-quoted they expand or end the command, so the command is not plain.
    A NUL byte is never accepted, an unclosed quote is not plain, and an unquoted `#` that starts a word is not
    plain when the command holds a line break (the shell would end that comment at the break and read what follows
    as a new command, while a single quote inside the comment would look like quoting here).
    An unquoted, unescaped shell operator character (`;`, `&`, `|`, `<`, `>`, `(`, `)`) chains, pipes or redirects,
    so the command is not plain; quoted (or backslash-escaped) it is a literal character of a word."""
    if not command or "\x00" in command:
        return False
    multiline = "\n" in command or "\r" in command
    quote = ""
    prev = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif quote == '"':
            if c in "$`\n\r":
                return False
            if c == "\\" and i + 1 < n:
                if command[i + 1] in "$`\n\r":
                    return False
                i += 1
            elif c == '"':
                quote = ""
        else:
            if c in "$`\n\r":
                return False
            if c == "\\":
                if i + 1 >= n or command[i + 1] in "$`\n\r":
                    return False
                i += 1
            elif c in "'\"":
                quote = c
            elif c in _SHELL_OPERATOR_CHARS:
                return False
            elif c == "#" and multiline and (not prev or prev in _WORD_BREAK):
                return False
        prev = command[i]
        i += 1
    return not quote


def _plain_words(command: str) -> list[str] | None:
    """Words of one plain command: None when it expands, chains, pipes, redirects or cannot be parsed.

    Quote-aware: newlines, `$` and backticks are accepted only inside single quotes (literal there, so a
    multi-line single-quoted task text is one word); anywhere else, or a NUL byte or an unbalanced quote,
    makes the command not plain (`_quotes_plain`). Operators are judged by that same scan: an unquoted one makes
    the command not plain, while a quoted `';'` or `'a|b'` is an ordinary word (the shell passes it on as text)."""
    if not _quotes_plain(command):
        return None
    words = _shell_words(command)
    if not words:
        return None
    return words


def _hansa_rest(command: str) -> list[str] | None:
    """The words after `hansa` of a plain command whose command word is exactly `hansa`; None otherwise.

    The command word is compared as written: a path such as /tmp/x/hansa is never this command."""
    words = _plain_words(command)
    if not words or words[0] != "hansa":
        return None
    return words[1:]


def _has_space(word: str) -> bool:
    return any(c.isspace() for c in word)


_CTRL_RE = re.compile(r"[\u0000-\u001F\u007F-\u009F]")
MAX_TIER0_REASON = 400


def sanitize_tier0_reason(reason: str) -> str:
    """A Tier-0 reason with secret-looking values redacted, control characters removed and its length capped."""
    from .evidence import redact_secrets_text

    text = redact_secrets_text(_CTRL_RE.sub(" ", reason or ""))
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text[:MAX_TIER0_REASON]


# ---------------------------------------------------------------------------------------------- path checks


def _homes(agy_home: Path | str | None = None) -> list[Path]:
    out: list[Path] = []
    for h in (os.path.expanduser("~"), agy_home):
        if h and os.path.isabs(str(h)):
            p = Path(os.path.normpath(str(h)))
            if p not in out:
                out.append(p)
    return out


def _real(p: Path | str) -> str:
    try:
        return os.path.realpath(str(p))
    except (OSError, ValueError):
        return os.path.normpath(str(p))


def _real_under(real_p: str, real_root: str) -> bool:
    if real_root == os.sep:
        return real_p.startswith(os.sep)
    return real_p == real_root or real_p.startswith(real_root.rstrip(os.sep) + os.sep)


def _ignores_case(root: str) -> bool:
    """Whether names on the volume a protected root lies on are looked up without regard to letter case, so that
    the root written in other letter case opens the same files (`realpath` keeps the letter case as written).
    Always so on macOS and Windows, whose volumes ignore it by default (on a macOS volume that does not, this only
    refuses more); elsewhere the disk is asked (`_volume_ignores_case`)."""
    if sys.platform in ("darwin", "win32"):
        return True
    return _volume_ignores_case(root)


# Answers of `_volume_ignores_case` kept for the life of the process: an "ignores case" answer always, a "respects
# case" answer only for a root that existed when it was asked (one made later may sit in a case-folding folder).
_CASE_ANSWERS: dict[str, bool] = {}
_MAX_CASE_ANSWERS = 256


def _volume_ignores_case(root: str) -> bool:
    """Whether the folder holding the deepest existing part of `root` (one whose name has letters) answers to that
    name in other letter case with the same file. A part that cannot be looked at counts as ignoring case. The
    answer is kept (`_CASE_ANSWERS`) unless it is "respects case" for a root that does not exist yet."""
    kept = _CASE_ANSWERS.get(root)
    if kept is not None:
        return kept
    answer, root_exists = _ask_volume_case(root)
    if answer or root_exists:
        if len(_CASE_ANSWERS) >= _MAX_CASE_ANSWERS:
            _CASE_ANSWERS.clear()
        _CASE_ANSWERS[root] = answer
    return answer


def _ask_volume_case(root: str) -> tuple[bool, bool]:
    """(whether the volume of `root` ignores letter case, whether `root` itself exists), asked on disk."""
    cur = os.path.normpath(root)
    root_exists = os.path.lexists(cur)
    while True:
        parent, name = os.path.split(cur)
        if not name:
            return False, root_exists
        other = name.swapcase()
        if other != name:
            try:
                st = os.lstat(cur)
            except (FileNotFoundError, NotADirectoryError):
                cur = parent
                continue
            except (OSError, ValueError):
                return True, root_exists
            try:
                alt = os.lstat(os.path.join(parent, other))
            except (FileNotFoundError, NotADirectoryError):
                return False, root_exists
            except (OSError, ValueError):
                return True, root_exists
            return (alt.st_dev, alt.st_ino) == (st.st_dev, st.st_ino), root_exists
        cur = parent


def _under_protected(real_p: str, root: str) -> bool:
    """Whether a path lies in a protected root (no-read or home credential): `_real_under`, and without regard to
    letter case where the root's volume ignores it (`_ignores_case`)."""
    if _real_under(real_p, root):
        return True
    return _ignores_case(root) and _real_under(real_p.casefold(), root.casefold())


def _holds_protected(real: str, root: str) -> bool:
    """Whether a folder is a protected root or holds one at some depth, by the same rule as `_under_protected`."""
    if _real_under(root, real):
        return True
    return _ignores_case(root) and _real_under(root.casefold(), real.casefold())


def _many_links(path: str) -> bool:
    """Whether `path` opens (through any link) a regular file with more than one link. Another name of such a file
    may lie in a protected place, where the floor would see it, so it counts as protected for reading and for any
    command that names it (a write to one is refused on its own: `protected_action`). A path that cannot be looked
    at opens no such file; a file on a read-only volume is not counted (`_counts_links`)."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return False
    return _counts_links(path, st)


def _counts_links(path: str, st: os.stat_result) -> bool:
    """Whether a file with status `st` counts as hardlinked: a regular file with more than one link, unless it lies
    on a read-only volume, where no new link to a protected file can be made (macOS mounts its system volume, with
    /usr/bin's many-linked programs, read-only). When the volume cannot be asked, the file counts."""
    if not (stat.S_ISREG(st.st_mode) and st.st_nlink > 1):
        return False
    try:
        return not os.statvfs(path).f_flag & os.ST_RDONLY
    except (OSError, ValueError, AttributeError):
        return True


def _hard_roots(no_read_roots: Iterable[Path], homes: Iterable[Path]) -> list[tuple[str, str]]:
    """(label, real path) of every no-read root and home credential folder.

    A no-read root's label is fixed (NO_READ_LABEL): a Tier-0 reason or audit row never echoes a configured or
    supplied no-read path. Home credential labels name only the fixed credential folder (`~/.ssh`, ...)."""
    out: list[tuple[str, str]] = []
    for nr in no_read_roots or []:
        out.append((NO_READ_LABEL, _real(nr)))
    for home in homes:
        for name in HOME_CREDENTIAL_NAMES:
            cred = home / name
            out.append((f"home credential path (~/{name})", _real(cred)))
            lexical = os.path.normpath(str(cred))
            if lexical != out[-1][1]:
                out.append((f"home credential path (~/{name})", lexical))
    return out


def _resolve_chain(raw_path: str, cwd: Path) -> list[Path]:
    """Resolve path and any intermediate symlink targets without failing on non-existent leaves.

    The walk starts from the path's normalized text; the chain also holds the path as written resolved the way the
    system opens it, each link before the `..` that follows it: normalizing first drops a link that a `..` follows
    (`link/../f` opens `f` beside the link's target, not beside the link)."""
    current = (cwd / raw_path) if not os.path.isabs(raw_path) else Path(raw_path)
    try:
        opened: Path | None = Path(os.path.realpath(str(current)))
    except (OSError, ValueError):
        opened = None
    seen: set[str] = set()
    chain: list[Path] = []
    cur_str = os.path.normpath(str(current))
    while cur_str not in seen:
        seen.add(cur_str)
        p = Path(cur_str)
        chain.append(p)
        try:
            real = Path(os.path.realpath(cur_str))
            if str(real) != cur_str:
                chain.append(real)
        except (OSError, ValueError):
            pass
        if os.path.islink(cur_str):
            try:
                target = os.readlink(cur_str)
                cur_str = os.path.normpath(os.path.join(os.path.dirname(cur_str), target))
                continue
            except OSError:
                break
        parent = os.path.dirname(cur_str)
        if parent == cur_str:
            break
        cur_str = parent
    if opened is not None and opened not in chain:
        chain.append(opened)
    return chain


def _is_under(path: Path, root: Path) -> bool:
    try:
        real_p = Path(os.path.realpath(str(path)))
        real_r = Path(os.path.realpath(str(root)))
        return real_p == real_r or real_r in real_p.parents
    except (OSError, ValueError):
        return False


def _is_protected_path(
    raw_path: str,
    cwd: Path,
    no_read_roots: list[Path],
    *,
    homes: list[Path] | None = None,
    hard_roots: list[tuple[str, str]] | None = None,
    check_names: bool = True,
) -> str:
    """Return reason string if path hits any protected config/secret/no_read root; '' if clear.

    A root is matched without regard to letter case where its volume ignores it (`_under_protected`), and a path
    that opens a regular file with more than one link counts as protected too (`_many_links`).
    `check_names` False skips only the protected-name pattern (for a grep pattern word), never the roots."""
    roots = hard_roots if hard_roots is not None else _hard_roots(no_read_roots, homes if homes is not None else _homes())
    for candidate in _resolve_chain(raw_path, cwd):
        s = str(candidate)
        if check_names and PROTECTED_PATH_RE.search(s):
            return PROTECTED_PATH_LABEL  # a fixed label: never the supplied file name or path
        real_c = _real(s)
        for label, root in roots:
            if _under_protected(s, root) or _under_protected(real_c, root):
                return label
    if _many_links(raw_path if os.path.isabs(raw_path) else os.path.join(str(cwd), raw_path)):
        return HARD_LINK_LABEL
    return ""


def path_is_protected(
    raw_path: str,
    cwd: Path,
    *,
    no_read_roots: list[Path] | None = None,
    agy_home: Path | str | None = None,
) -> bool:
    """Whether Tier 0 protects `raw_path` (a protected name, a no-read root or a home credential folder), by the
    same rules as `protected_action`. Hansa's own code asks this before it opens a file to compare its content
    (a stale-read check, a cache key), so it never reads what an agent may not; anything unclear counts as protected."""
    try:
        homes = _homes(agy_home)
        hard = _hard_roots(no_read_roots or [], homes)
        return any(
            _is_protected_path(p, Path(cwd), no_read_roots or [], hard_roots=hard)
            for p in _expand_home(str(raw_path), homes)
        )
    except (OSError, ValueError, TypeError):
        return True


def _expand_home(word: str, homes: list[Path]) -> list[str]:
    """The shell's tilde expansion of a word, once for each home it may stand for."""
    if not word.startswith("~"):
        return [word]
    head, sep, tail = word[1:].partition("/")
    if head:  # ~user
        expanded = os.path.expanduser("~" + head)
        if expanded.startswith("~"):
            return [word]
        return [expanded + (sep + tail if sep else "")]
    return [str(h) + (("/" + tail) if sep else "") for h in homes] or [word]


def _globstar(comp: str) -> bool:
    """Whether one component of a glob is `**` (or more stars): zsh, macOS's default shell, and bash with globstar
    match it to any number of folders, none included, so it is read so here. zsh's `***` also follows links into
    the folders it goes through; that is not followed here, so a word holding one is never approved (`_odd_glob`)."""
    return len(comp) > 1 and not comp.strip("*")


def _odd_glob(command: str) -> bool:
    """Whether a shell command holds, outside quotes and not escaped, a glob form Python's fnmatch reads otherwise
    than bash and zsh do: a bracket expression negated with `^` (`[^x]`: fnmatch reads the characters `^` and `x`),
    a character class, equivalence class or collating symbol (`[[:alpha:]]`, `[=a=]`, `[.a.]`, which fnmatch does
    not know), or zsh's `***`, which follows links. For those forms the floor's root match and expansion may find
    less than the shell does, so the command is never approved here (fail closed). Quoted, they are the program's own
    pattern (`grep '[^x]' FILE`) and do not count."""
    quote = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            i += 1
        elif quote == '"':
            quote = "" if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c == "[" and command[i + 1:i + 2] in ("^", ":", "=", "."):
            return True
        elif command.startswith("***", i):
            return True
        i += 1
    return False


def _globstar_reaches(comps_p: list[str], comps_r: list[str]) -> bool:
    """Whether a glob's components, a `**` among them standing for any number of folders, may name the root whose
    components are `comps_r`, a folder above it or a path below it: they match its leading components and end
    there, or match all of them. Each pattern place is tried once for each of the root's components."""
    m = len(comps_p)

    def none_more(places: set[int]) -> set[int]:  # a `**` may stand for no folder
        out, todo = set(places), list(places)
        while todo:
            k = todo.pop()
            if k < m and _globstar(comps_p[k]) and k + 1 not in out:
                out.add(k + 1)
                todo.append(k + 1)
        return out

    places = none_more({0})
    for part in comps_r:
        if m in places:
            return True  # the whole pattern matched: it names a folder above the root, or the root
        places = none_more({k if _globstar(comps_p[k]) else k + 1 for k in places
                            if _globstar(comps_p[k]) or fnmatch.fnmatchcase(part, comps_p[k])})
        if not places:
            return False
    return True  # the whole root matched: the pattern names it or a path below it


def _glob_reaches(pattern: str, hard: list[tuple[str, str]]) -> str:
    """The label of a restricted root a glob pattern may name (or name a folder above), '' if none.

    Matched component by component without touching the disk, so a folder that cannot be listed still counts;
    a pattern's `*` is taken to match a leading dot too (stricter than a shell), a `**` component any number of
    folders (`_globstar`), and letter case is ignored where the root's volume ignores it (`_ignores_case`)."""
    comps_p = pattern.split(os.sep)
    any_depth = any(_globstar(c) for c in comps_p)
    for label, root in hard:
        comps_r = root.split(os.sep)
        if any_depth:
            if _globstar_reaches(comps_p, comps_r) or (_ignores_case(root) and _globstar_reaches(
                    [c.casefold() for c in comps_p], [c.casefold() for c in comps_r])):
                return label
            continue
        n = min(len(comps_p), len(comps_r))
        if not any(c in comps_p[i] for i in range(n) for c in "*?["):
            continue
        if all(fnmatch.fnmatchcase(comps_r[i], comps_p[i]) for i in range(n)) or (_ignores_case(root) and all(
            fnmatch.fnmatchcase(comps_r[i].casefold(), comps_p[i].casefold()) for i in range(n)
        )):
            return label
    return ""


def _glob_forms(expanded: str, cwd: Path) -> tuple[str, list[str]]:
    """(the pattern to expand, the forms `_glob_reaches` compares with the roots) of one glob word.

    The pattern is the word joined to the working folder as written, not normalized: the system resolves each link
    before a `..` that follows it. It is compared normalized, and with its fixed leading folders resolved (the roots
    are real paths: a pattern under /tmp still reaches a no-read root under /private/tmp, one after `link/..` the
    place beside the link's target)."""
    raw = expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded)
    comps = raw.split(os.sep)
    k = next((i for i, c in enumerate(comps) if any(ch in c for ch in "*?[")), None)
    written = [raw]
    if k:
        written.append(os.path.join(_real(os.sep.join(comps[:k]) or os.sep), *comps[k:]))
    forms = [os.path.normpath(w) for w in written]
    forms.extend(c for c in map(_climbed_form, written) if c)
    return raw, list(dict.fromkeys(forms))


def _climbed_form(written: str) -> str:
    """For a glob whose `**` a `..` follows: everything below the folder those `..` may climb to from the folder
    before the `**` (`a/**/../x` may name `a/b/x` or a folder beside `a`), which normalizing would lose; '' else."""
    comps = written.split(os.sep)
    star = next((i for i, c in enumerate(comps) if _globstar(c)), None)
    if star is None or ".." not in comps[star + 1:]:
        return ""
    ups = comps[star + 1:].count("..")
    return os.path.normpath(os.path.join(os.sep.join(comps[:star]) or os.sep, *([".."] * ups), "**"))


class _GlobTooWide(Exception):
    """A glob whose expansion would list more folders, or match more paths, than the floor looks at
    (`_MAX_GLOB_MATCHES`): it is refused (`GLOB_TOO_WIDE`), as what lies past the bound is never checked."""


def _glob_including_hidden(pattern: str) -> list[str]:
    """Expand an absolute glob, including dotfiles, on Python 3.9 as well. A `..` in it is left to the system, which
    resolves each link before it (`_glob_forms`). A `**` component stands for any number of folders, none included
    (`_globstar`: zsh's and bash's globstar reading), gone down into without following links; a last `**` for every
    path below too. A `**` that is not the last part also matches each link to a folder it meets, without going into
    it, so `a/**/x` still finds `a/link/x` as the one-level reading (`**` as `*`) does. Component by component, in a
    loop: raises _GlobTooWide as soon as more than _MAX_GLOB_MATCHES
    folders would be listed, or more than _MAX_GLOB_MATCHES paths matched at one component."""
    comps = pattern.split(os.sep)
    first = next((k for k, c in enumerate(comps) if any(ch in c for ch in "*?[")), None)
    if first is None:
        return [pattern] if os.path.lexists(pattern) else []
    current = [os.sep.join(comps[:first]) or os.sep]
    listed = 0

    def counted(found: list[str]) -> None:
        if len(found) > _MAX_GLOB_MATCHES:
            raise _GlobTooWide

    def listing() -> None:  # one more folder to list
        nonlocal listed
        listed += 1
        if listed > _MAX_GLOB_MATCHES:
            raise _GlobTooWide

    for k in range(first, len(comps)):
        comp, last = comps[k], k == len(comps) - 1
        found: list[str] = []
        for parent in current:
            if _globstar(comp):
                found.append(parent)
                stack = [parent]
                while stack:
                    folder = stack.pop()
                    listing()
                    try:
                        with os.scandir(folder) as entries:
                            for entry in entries:
                                below = entry.is_dir(follow_symlinks=False)
                                if below:
                                    stack.append(entry.path)
                                # a link to a folder is a match too, not gone down into: what follows the `**`
                                # is looked for through it (bash without globstar, `sh -c` and zsh's `***/` do go
                                # through it), and each match is checked where it really points
                                linked = not below and not last and entry.is_symlink() and entry.is_dir()
                                if below or last or linked:
                                    found.append(entry.path)
                                    counted(found)
                    except OSError:
                        continue
            elif any(ch in comp for ch in "*?["):
                listing()
                try:
                    names = os.listdir(parent)
                except OSError:
                    continue
                found.extend(os.path.join(parent, entry) for entry in fnmatch.filter(names, comp))
            else:
                path = os.path.join(parent, comp)
                if os.path.lexists(path):
                    found.append(path)
            counted(found)
        current = found
    return current


def _has_brace_expansion(word: str) -> bool:
    return bool(re.search(r"\{[^{}]*(?:,|\.\.)[^{}]*\}", word))


@dataclass
class _PathScope:
    refusal: str = ""   # a protected / no-read / credential path, or a recursive read over one: hard deny
    outside: bool = False  # a path outside the desk and the lane repositories
    unclear: str = ""   # cannot be resolved here (brace expansion, an unknown `~` form, a read following links)
    looked: int = 0     # folder entries looked at so far for this command (`_folder_refusal`)
    walked: set = field(default_factory=set)  # the real folders already gone down into for this command


# How many folder entries, for one command or one search tool call, are looked at on disk to decide whether a
# recursive read or a folder search reaches a protected entry (`_folder_refusal`); reaching it refuses the read.
_MAX_FOLDER_ENTRIES = 5000
NARROWER_FOLDER = "search a narrower folder that holds none of them"
# A reading command whose paths cannot all be worked out here: never approved by Tier 0.
UNSCOPED_READ = "the paths it reads cannot be worked out"
# `~-`, `~+`, `~N`, `~+N`, `~-N` (the shell's previous, current and stacked folders) and `~NAME` for no known user
TILDE_READ = "a ~ form other than ~, ~/... or ~USER, whose folder cannot be worked out here"
NUL_REASON = "command holds a NUL byte, which no shell command needs and which hides what the shell would run"
# A glob whose expansion goes past _MAX_GLOB_MATCHES folders listed or paths matched (`_GlobTooWide`): what lies past
# that is not looked at, so it may reach a protected path. Refused on the hard floor, never approved unchecked.
GLOB_TOO_WIDE = (
    "a glob that reaches too many files or folders to check them all for protected paths; name a narrower path or "
    "fewer files or folders"
)
# A glob word whose matches Python's fnmatch would read differently from the shell, so neither the protected-root
# match nor the expansion here can be trusted to find all the shell finds (`_odd_glob`): never approved by Tier 0.
ODD_GLOB = (
    "a glob form the floor cannot match as the shell does (a `[^...]` or `[[:class:]]` bracket expression, or "
    "zsh's link-following `***`)"
)


def _protected_place(real: str, hard: list[tuple[str, str]]) -> str:
    """The label of what a real path is protected as, by name or by root, or holds as a root below it; '' if none."""
    if PROTECTED_PATH_RE.search(real):
        return PROTECTED_PATH_LABEL
    for label, root in hard:
        if _under_protected(real, root) or _holds_protected(real, root):
            return label
    if _many_links(real):
        return HARD_LINK_LABEL
    return ""


def _folder_refusal(folder: str, hard: list[tuple[str, str]], scope: _PathScope, *, follow_links: bool = False) -> str:
    """Why a recursive read or a folder search of `folder` is refused, '' when it is not.

    Refused when the folder holds, at any depth, a no-read root or home credential folder (`hard`, compared without
    regard to letter case where its volume ignores it), an entry the floor protects by name (PROTECTED_PATH_RE:
    `secrets/`, `.hansa/`, `.agents/`, a repository's `.git/config`, ...) or a regular file with more than one link
    (`_many_links`: another name of it may lie in a protected place), looked for on disk; also when a folder in it
    cannot be listed, or when more than _MAX_FOLDER_ENTRIES entries (counted across the whole command in
    `scope.looked`) would have to be looked at. Hidden entries count for every program, rg too: its ignore files
    and globs can bring them back in.

    Links in the folder are not followed for a shell read, as a recursive read that does not follow links reads them
    (one that follows links is never approved: `_reader_scope`). With `follow_links` (Antigravity's folder-search
    tools, which may follow them) each link met is followed, within the same count of entries: one that leads into a
    protected place, or to a folder holding one, refuses the search."""
    real = _real(folder)
    for label, root in hard:
        if _holds_protected(real, root):
            return f"a folder holding {label}; {NARROWER_FOLDER}"
    stack = [folder]
    followed = {real}
    try:
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    scope.looked += 1
                    if scope.looked > _MAX_FOLDER_ENTRIES:
                        return (f"folders with more than {_MAX_FOLDER_ENTRIES} entries, too many to check for "
                                f"protected paths; {NARROWER_FOLDER}")
                    if PROTECTED_PATH_RE.search(entry.path):
                        return f"a folder holding {PROTECTED_PATH_LABEL} at some depth; {NARROWER_FOLDER}"
                    if follow_links and entry.is_symlink():
                        target = _real(entry.path)
                        why = _protected_place(target, hard)
                        if why:
                            return f"a folder holding a link into {why}; {NARROWER_FOLDER}"
                        if target not in followed and os.path.isdir(target):
                            followed.add(target)
                            stack.append(target)
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False) and _counts_links(
                            entry.path, entry.stat(follow_symlinks=False)):
                        return f"a folder holding {HARD_LINK_LABEL}; {NARROWER_FOLDER}"
    except (OSError, ValueError):
        return f"a folder that cannot be listed in full, so it may hold a protected path; {NARROWER_FOLDER}"
    return ""


def _scope_one(
    word: str,
    cwd: Path,
    *,
    homes: list[Path],
    hard: list[tuple[str, str]],
    allowed: list[str],
    no_read_roots: list[Path],
    scope: _PathScope,
    check_names: bool = True,
    count_outside: bool = True,
    recursive: bool = False,
) -> None:
    if scope.refusal or not word:
        return
    if check_names and _has_brace_expansion(word):
        scope.unclear = scope.unclear or "brace expansion in a path argument"
    for expanded in _expand_home(word, homes):
        targets = [expanded]
        walked = [expanded]  # what a recursive read goes down into: the word, or a glob's matches
        if any(c in expanded for c in "*?["):
            base, forms = _glob_forms(expanded, cwd)
            why = next((w for w in (_glob_reaches(f, hard) for f in forms) if w), "")
            if why:
                scope.refusal = why
                return
            try:
                matches = _glob_including_hidden(base)
            except _GlobTooWide:
                scope.refusal = GLOB_TOO_WIDE
                return
            except (OSError, ValueError, re.error):
                matches = []
            # the folder part before the first pattern character is read too
            static = re.split(r"[*?\[]", expanded, maxsplit=1)[0]
            static_dir = os.path.dirname(static) if not static.endswith("/") else static
            targets = [*matches, static_dir or "."]
            walked = matches
        for t in targets:
            why = _is_protected_path(t, cwd, no_read_roots, hard_roots=hard, check_names=check_names)
            if why:
                scope.refusal = why
                return
            full = t if os.path.isabs(t) else os.path.join(str(cwd), t)
            real_t = _real(full)
            if count_outside and not any(_real_under(real_t, r) for r in allowed):
                scope.outside = True
            if recursive and t in walked and os.path.isdir(full) and real_t not in scope.walked:
                scope.walked.add(real_t)
                why = _folder_refusal(full, hard, scope)
                if why:
                    scope.refusal = why
                    return


def _long_options(name: str, known: Iterable[str]) -> tuple[str, ...]:
    """The long options of `known` one option word (its name, without `=VALUE`) names, as getopt_long reads it: its
    exact name alone, else each option it is a start of, from `--` and one letter on (`--rec` for `--recursive`).
    More than one is a word the program refuses as ambiguous; the caller then takes each of them (fail closed)."""
    known = tuple(known)
    if name in known:
        return (name,)
    if len(name) < 3 or not name.startswith("--"):
        return ()
    return tuple(o for o in known if o.startswith(name))


def _reader_start(words: list[str]) -> tuple[int, list[str]] | None:
    """(where the program is, the `NAME=VALUE` words set for it) of a command's words, past `NAME=VALUE` assignments
    and one `env` that only sets or unsets variables (`env -i`, `-u NAME`, `--`); None when env is given any other
    option (`-C DIR`, `-S STRING`, ...), which is not read here, or no program follows."""
    sets: list[str] = []
    i = 0
    while i < len(words) and _ASSIGNMENT_RE.match(words[i]):
        sets.append(words[i])
        i += 1
    if i < len(words) and words[i] == "env":
        i += 1
        options = True
        while i < len(words):
            w = words[i]
            if _ASSIGNMENT_RE.match(w):
                sets.append(w)
                options = False
            elif not options or not w.startswith("-"):
                break
            elif w == "--":
                options = False
            elif w in _ENV_NAME_OPTIONS:
                i += 1  # its variable name
            elif not (w in _ENV_FLAGS or w.startswith("--unset=") or (w.startswith("-u") and w[2:3] != "-")):
                return None
            i += 1
    return (i, sets) if i < len(words) else None


def _unquoted_marks(command: str, count: int) -> list[tuple[bool, bool]]:
    """For each word of a plain command (`_plain_words`), whether it holds an unquoted, unescaped glob character
    (`*`, `?`, `[`) and whether it holds an unquoted brace expansion (`{a,b}`, `{1..3}`): the shell turns such a word
    into other words, or into several. When the scan does not give `count` words, every word is taken to hold both
    (fail closed)."""
    out: list[tuple[bool, bool]] = []
    text: list[str] = []  # the word's characters, each quoted or escaped one as `_` (so it starts no expansion)
    glob = in_word = False
    quote = ""
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
            text.append("_")
        elif quote == '"':
            if c == "\\" and i + 1 < n and command[i + 1] in '\\"$`':
                i += 1
            quote = "" if c == '"' else quote
            text.append("_")
        elif c in " \t":
            if in_word:
                out.append((glob, _has_brace_expansion("".join(text))))
            text, glob, in_word = [], False, False
        else:
            in_word = True
            if c == "\\":
                i += 1
                text.append("_")
            elif c in "'\"":
                quote = c
            else:
                glob = glob or c in "*?["
                text.append(c)
        i += 1
    if in_word:
        out.append((glob, _has_brace_expansion("".join(text))))
    return out if len(out) == count else [(True, True)] * count


def _read_options(args: list[str], table: _Options) -> tuple[list[tuple[str, str | None]], list[int], bool]:
    """(each option given, by the name `table` knows it by, with its value or None; the places in `args` of the
    words that are not options (a pattern, the operands); whether the reading is unsure), as getopt_long reads a
    reading program's arguments: options may follow operands, `--` ends them, a cluster of short options ends at the
    first that takes a value. Unsure when a word names no option of the table, names more than one (an ambiguous
    start), or gives a flag a value: the program refuses such a word, or reads it some way the table does not know."""
    options: list[tuple[str, str | None]] = []
    positional: list[int] = []
    unsure = False
    i, end_opts = 0, False
    while i < len(args):
        w = args[i]
        i += 1
        if end_opts or w == "-" or not w.startswith("-"):
            positional.append(i - 1)
            continue
        if w == "--":
            end_opts = True
            continue
        if w.startswith("--"):
            name, eq, val = w.partition("=")
            found = table.long(name)
            if len(found) != 1:
                unsure = True
                options.extend((o, val if eq else None) for o, _kind in found)
                continue
            option, kind = found[0]
            if kind == "value" and not eq:
                val = args[i] if i < len(args) else ""
                i += 1
            elif kind == "flag" and eq:
                unsure = True
            options.append((option, val if kind == "value" or eq else None))
            continue
        for k, ch in enumerate(w[1:], start=1):
            if ch in table.values:
                val = w[k + 1:]
                if not val:
                    val = args[i] if i < len(args) else ""
                    i += 1
                options.append((f"-{ch}", val))
                break
            if ch not in table.flags:
                unsure = True  # an option it does not know: what follows is read as more letters, and looked at
            options.append((f"-{ch}", None))
    return options, positional, unsure


def _read_find(args: list[str]) -> tuple[list[int], list[str], list[tuple[str, int]], bool, bool]:
    """(the places of find's starting points in `args`, the starting points stuck to BSD's -f, (primary, place of its
    value) for each value in the expression, whether it follows links, whether the reading is unsure) of find's
    arguments: its leading options up to the first other word or a `--`, its starting points up to the first word of
    the expression, then the expression, primary by primary. Unsure on a primary neither GNU nor BSD find has, or a
    word of the expression no primary takes."""
    starts: list[int] = []
    stuck: list[str] = []
    values: list[tuple[str, int]] = []
    unsure = False
    # -L before the starting points or -follow anywhere, judged generously: an L in any word of single-dash letters
    # (also after them, which find refuses, or in a value: fail closed; no primary of either find holds an L)
    follows = any(w == "-follow" or re.fullmatch(r"-[A-Za-z]*L[A-Za-z]*", w) for w in args)
    i = 0
    while i < len(args):  # its options before the starting points
        w = args[i]
        if w == "--":
            i += 1
            break
        if _FIND_GLOBAL_OPTIONS_RE.fullmatch(w) or _FIND_OPTIMIZE_RE.fullmatch(w):
            i += 1
        elif w == "-D":
            i += 2  # GNU: what to debug
        elif w.startswith("-f") and w not in _FIND_F_PREDICATES:
            if w[2:]:
                stuck.append(w[2:])  # BSD: -fPATH
            else:
                starts.append(i + 1)  # BSD: -f PATH
            i += 1 if w[2:] else 2
        else:
            break
    while i < len(args) and not (args[i].startswith("-") or args[i] in ("(", "!", ")")):
        starts.append(i)
        i += 1
    while i < len(args):  # its expression
        w = args[i]
        i += 1
        if w in _FIND_COMMAND_PRIMARIES:
            while i < len(args) and args[i] not in (";", "+"):
                values.append((w, i))
                i += 1
            i += 1
        elif w in _FIND_NAME_PREDICATES or w in _FIND_FILE_PRIMARIES or _FIND_NEWER_RE.fullmatch(w):
            values.append((w, i))
            i += 1
        elif w == "-fprintf":
            values.extend(((w, i), ("-printf", i + 1)))
            i += 2
        elif w == "-depth" and i < len(args) and re.fullmatch(r"[-+]?\d+", args[i]):
            i += 1  # BSD: -depth N
        elif w not in _FIND_FLAG_PRIMARIES:
            unsure = True  # a primary neither find has, or a word in the expression no primary takes
            if not w.startswith("-"):
                values.append(("", i - 1))
    return [s for s in starts if s < len(args)], stuck, [(p, v) for p, v in values if v < len(args)], follows, unsure


def _names_existing(word: str, cwd: Path, homes: list[Path], *, glob: bool) -> bool:
    """Whether a word names something on disk: itself, or (`glob`) any path its glob characters match. An empty word
    names nothing (every reading program refuses it), although it would resolve to the working folder."""
    if not word:
        return False
    for expanded in _expand_home(word, homes):
        # as written, not normalized: the system resolves each link before a `..` that follows it
        full = expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded)
        if os.path.lexists(full):
            return True
        if glob and any(c in expanded for c in "*?["):
            try:
                if _glob_including_hidden(full):
                    return True
            except (_GlobTooWide, OSError, ValueError, re.error):
                return True  # it names something; checked as a path, a glob too wide is refused (`_scope_one`)
    return False


def _generous_reading(prog: str, args: list[str]) -> tuple[bool, bool]:
    """(whether the command may read recursively, whether it may follow links inside its folders), judged
    generously: a recursion or link-following letter anywhere in a word that starts with one dash (wherever the
    reading put that word: a cluster cut short by a letter that takes a value on one platform only, a word taken as
    a value), and a long option word whose name is a start of one of those options' names, in any program's
    spelling (rg's included, which takes exact names only)."""
    rec_letters, follow_letters = _RECURSIVE_LETTERS.get(prog, ""), _FOLLOW_LETTERS.get(prog, "")
    rec_long = [o for o in _RECURSIVE_OPTIONS.get(prog, ()) if o.startswith("--")]
    follow_long = [o for o in _FOLLOW_OPTIONS.get(prog, ()) if o.startswith("--")]
    recursive = follows = False
    for w in args:
        if w.startswith("--"):
            name = w.partition("=")[0]
            if len(name) > 2:
                recursive = recursive or any(o.startswith(name) for o in rec_long)
                follows = follows or any(o.startswith(name) for o in follow_long)
        elif w.startswith("-") and len(w) > 1:
            recursive = recursive or any(c in rec_letters for c in w[1:])
            follows = follows or any(c in follow_letters for c in w[1:])
    return recursive, follows


def _unknown_tilde(word: str) -> bool:
    """Whether a word starts with a `~` form other than `~`, `~/...` and `~USER[/...]` for a user this system knows
    (`~-`, `~+`, `~2`, `~+1`, `~-1`, `~nobody-here`): the shell reads another folder for it, or none."""
    if not word.startswith("~"):
        return False
    head = word[1:].partition("/")[0]
    return bool(head) and os.path.expanduser("~" + head).startswith("~")


def _existing_refusal(
    word: str, cwd: Path, *, homes: list[Path], hard: list[tuple[str, str]], allowed: list[str],
    no_read_roots: list[Path], scope: _PathScope,
) -> None:
    """Check a word that names something on disk as an operand is checked, whatever the reading made of it: its
    protected names and roots (`scope.refusal`), and whether it lies outside the desk and the lane repositories
    (`scope.outside`). The word is taken literally: glob characters in it are not expanded here."""
    if scope.refusal or not word:
        return
    for expanded in _expand_home(word, homes):
        full = expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded)  # as written: `link/..`
        if not os.path.lexists(full):
            continue
        why = _is_protected_path(full, cwd, no_read_roots, hard_roots=hard)
        if why:
            scope.refusal = why
            return
        if not any(_real_under(_real(full), r) for r in allowed):
            scope.outside = True


def _word_parts(word: str) -> list[str]:
    """The strings one word may name a file or folder by: the word, what follows its first and its last `=`
    (`--option=VALUE`), and for a cluster of short options every rest of it after its first letter (a value stuck to
    whichever letter takes one)."""
    out = [word]
    if "=" in word:
        out += [word.partition("=")[2], word.rpartition("=")[2]]
    if word.startswith("-") and not word.startswith("--"):
        out += [word[k:] for k in range(2, len(word))]
    return [p for p in dict.fromkeys(out) if p]


def _reader_scope(
    command: str,
    cwd: Path,
    *,
    homes: list[Path],
    hard: list[tuple[str, str]],
    allowed: list[str],
    no_read_roots: list[Path],
) -> _PathScope | None:
    """Path scope of one plain reading command (hansa/helper_bash.READERS), also behind `NAME=VALUE` assignments and
    an `env` that only sets variables (`_reader_start`); None for any other command.

    grep, rg, ls, diff and find are read with their own tables of options (`_OPTION_TABLES`, `_read_find`): the
    operands (the files and folders it reads) apart from option values and grep's or rg's search pattern, which are
    checked as paths when they look like one, or against the roots only. Recursion and link following are read
    generously (`_generous_reading`), and diff given a folder is a recursive read of it. A recursive read (grep -r,
    rg, find, ls -R, diff of folders) goes down into each operand (`_folder_refusal`) and, whatever the reading made
    of it, into every word of the command that names a folder (also after `=`, and the folders an unquoted glob
    matches); every word that names a file on disk is checked as an operand is (`_existing_refusal`). It goes down
    into the working folder too when it has no operand, and whenever the reading is unsure: an option its table does
    not know, an operand that does not exist (or is empty), or a word other than an operand the shell expands (an
    unquoted glob that matches, so the words after it move). Any unquoted brace expansion, and a `~` form whose
    folder cannot be worked out here (`_unknown_tilde`), leaves its paths unknown (never approved)."""
    words = _plain_words(command)
    start = _reader_start(words) if words else None
    if start is None or words[start[0]] not in helper_bash.READERS:
        return None
    at, sets = start
    prog, args = words[at], words[at + 1:]
    marks = _unquoted_marks(command, len(words))[at + 1:]
    scope = _PathScope()
    kw = dict(homes=homes, hard=hard, allowed=allowed, no_read_roots=no_read_roots, scope=scope)
    # The working folder is always read from (relative paths, or no path at all).
    _scope_one(str(cwd), cwd, **kw)
    if scope.refusal:
        return scope
    if any(brace for _glob, brace in marks):
        scope.unclear = scope.unclear or "brace expansion in an argument"
    if _odd_glob(command):
        scope.unclear = scope.unclear or ODD_GLOB
    set_values = [p for s in sets for p in dict.fromkeys((s.partition("=")[2], s.rpartition("=")[2])) if p]
    if any(_unknown_tilde(part) for w in args for part in _word_parts(w)) or any(map(_unknown_tilde, set_values)):
        scope.unclear = scope.unclear or TILDE_READ

    operands: list[int] = []  # places in args of the files and folders it reads: gone down into when recursive
    extra: list[str] = []  # other words it reads as files or folders (diff --from-file=DIR, BSD find -fDIR)
    files: list[str] = []  # option values and a pattern that look like paths: checked as paths
    loose: list[str] = []  # words that may be a path or a pattern: checked against the roots, not the names
    recursive = unsure = False
    follows = False  # a recursive read that follows symbolic links inside its folders (_FOLLOW_OPTIONS)
    for s in sets:  # a value set for it (`RIPGREP_CONFIG_PATH=FILE`) is checked as a path
        files.extend(dict.fromkeys((s.partition("=")[2], s.rpartition("=")[2])))
    env_name = _LINK_FOLLOWING_ENV.get(prog, "")
    env_follows = bool(env_name) and (env_name in os.environ or any(s.partition("=")[0] == env_name for s in sets))

    if prog in _OPTION_TABLES:
        table = _OPTION_TABLES[prog]
        options, positional, unsure = _read_options(args, table)
        recursive, follows = _generous_reading(prog, args)
        recursive = recursive or prog == "rg"
        pattern_given = prog not in ("grep", "rg")
        # --no-dereference counts only when no word could also be read as another option
        no_dereference = prog == "diff" and any(n == "--no-dereference" for n, _v in options) and not any(
            len(found) > 1 and any(o == "--no-dereference" for o, _k in found)
            for found in (table.long(w.partition("=")[0]) for w in args if w.startswith("--")))
        for name, val in options:
            recursive = recursive or name in _RECURSIVE_OPTIONS.get(prog, ())
            if prog == "grep" and name in ("-d", "--directories") and val and "recurse".startswith(val.lower()):
                recursive = True
            follows = follows or name in _FOLLOW_OPTIONS.get(prog, ())
            if val is None:
                pattern_given = pattern_given or (prog == "rg" and name == "--files")
                continue
            if prog in ("grep", "rg") and name in _PATTERN_OPTIONS:
                pattern_given = True
                loose.append(val)
            elif prog in ("grep", "rg") and name in (*_PATTERN_FILE_OPTIONS, *_SKIP_FILE_OPTIONS[prog]):
                pattern_given = pattern_given or name in _PATTERN_FILE_OPTIONS
                files.append(val)  # a file of patterns or of names to skip: never an operand
            elif prog in ("grep", "rg"):
                if "/" in val or val.startswith("~"):
                    loose.append(val)
            elif prog == "diff" and name in _DIFF_OPERAND_OPTIONS:
                extra.append(val)
            else:
                files.append(val)  # an ls or diff option's value
        if positional and not pattern_given:
            # the search pattern: never an operand, even when it looks like a path
            pattern = args[positional.pop(0)]
            (files if "/" in pattern or pattern.startswith(("~", ".")) else loose).append(pattern)
        operands = positional
        # diff compares the files its links point to unless told not to
        follows = follows or (prog == "diff" and not no_dereference)
    elif prog == "find":
        recursive = True
        operands, extra, find_values, follows, unsure = _read_find(args)
        for primary, place in find_values:
            w = args[place]
            if primary in _FIND_NAME_PREDICATES or primary == "-printf":
                continue  # a name pattern, size, time, format, ...: not a path
            if "/" in w or w.startswith("~") or w in (".", ".."):
                files.append(w)  # a file a test compares with (-newer FILE, -samefile FILE, ...)
            else:
                loose.append(w)
            if primary == "-files0-from":
                scope.unclear = scope.unclear or UNSCOPED_READ  # the paths to search are read from a file
    else:
        # cat, head, tail, wc, file, stat, pwd: every word that is not an option is a file it reads
        end_opts = False
        for k, w in enumerate(args):
            if not end_opts and w == "--":
                end_opts = True
                continue
            if end_opts or not w.startswith("-") or w == "-":
                operands.append(k)
                continue
            name, eq, val = w.partition("=")
            short = "" if w.startswith("--") else w[1:]
            if (prog == "wc" and _long_options(name, ("--files0-from",))) or (
                    prog == "file" and (_long_options(name, ("--files-from",)) or "f" in short)):
                scope.unclear = scope.unclear or UNSCOPED_READ  # it reads the names of what it reads from a file
            if eq:
                files.append(val)
            elif not w.startswith("--") and ("/" in w or "~" in w):
                # a value stuck to a short option (-m/path): the rest after the letter, and from its first ~ or /
                files.append(w[2:])
                first = min(k for k in (w.find("/"), w.find("~")) if k >= 0)
                files.append(w[first:])

    if env_follows:
        recursive = follows = True  # options from outside its words: they may follow links and make grep recursive
    # A word the shell expands (an unquoted glob that matches) other than an operand: the words after it move, so
    # what the program reads is not what was read here. Its matches are checked as paths, and the reading is unsure.
    for k, (glob, _brace) in enumerate(marks):
        if glob and k not in operands and _names_existing(args[k], cwd, homes, glob=True):
            files.append(args[k])
            unsure = True
    for p in operands:
        if not _names_existing(args[p], cwd, homes, glob=bool(marks[p][0])):
            unsure = True  # an operand that is not there (or empty): the program may read something else, or nothing
    if prog == "diff" and (any(_names_folder(args[p], cwd, homes, glob=bool(marks[p][0])) for p in operands)
                           or any(_names_folder(e, cwd, homes, glob=False) for e in extra if e)):
        recursive = True  # diff given a folder reads the files in it, even without -r: looked at as a recursive read
    for words_of, how in (([args[p] for p in operands], dict(recursive=recursive)), (extra, dict(recursive=recursive)),
                          (files, {}), (loose, dict(check_names=False, count_outside=False))):
        for p in words_of:
            _scope_one(p, cwd, **kw, **how)
            if scope.refusal:
                return scope
    # every word that names a file or folder on disk, whatever the reading made of it (a pattern, a pattern file, an
    # option's value, a value in find's expression), is checked as an operand is
    for w in args:
        for part in _word_parts(w):
            _existing_refusal(part, cwd, **kw)
            if scope.refusal:
                return scope
    if recursive:
        # every word that names a folder, whatever the reading made of it, is gone down into
        for k, w in enumerate(args):
            for part in _word_parts(w):
                if _names_folder(part, cwd, homes, glob=bool(marks[k][0])):
                    _scope_one(part, cwd, **kw, recursive=True, check_names=False, count_outside=False)
                    if scope.refusal:
                        return scope
        for part in set_values:
            if _names_folder(part, cwd, homes, glob=False):
                _scope_one(part, cwd, **kw, recursive=True, check_names=False, count_outside=False)
                if scope.refusal:
                    return scope
    if recursive and (unsure or not [p for p in operands if args[p]]):
        _scope_one(str(cwd), cwd, **kw, recursive=True)
    if recursive and follows and not scope.refusal:
        # a link inside the folder may lead anywhere: never approved here (denied for the read-only helpers)
        scope.unclear = scope.unclear or "a recursive read that follows symbolic links"
    return scope


def _names_folder(word: str, cwd: Path, homes: list[Path], *, glob: bool) -> bool:
    """Whether a word names a folder on disk: itself, or (`glob`, an unquoted glob) any folder it matches."""
    for expanded in _expand_home(word, homes):
        full = expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded)  # as written: `link/..`
        if os.path.isdir(full):
            return True
        if glob and any(c in expanded for c in "*?["):
            try:
                if any(os.path.isdir(m) for m in _glob_including_hidden(full)):
                    return True
            except (_GlobTooWide, OSError, ValueError, re.error):
                return True
    return False


# Options of the prose-taking hansa commands, per command, exactly as hansa/cli.py's argparse defines them (a test
# compares these tables with the real parser): a flag takes no value; a text option's value is free text (prose);
# every other option's value (ids, choices, numbers, models, lanes, and the files of --file / --attach) is checked.
# `--desk` is hansa's global option: after the command it never names this desk (see _pin_desk), so it is checked.
_VERIFY_FLAGS, _VERIFY_TEXT, _VERIFY_VALUES = ("--verify",), ("--verify-note",), ("--verify-lane", "--verify-effort")
_PROSE_FORM_OPTIONS: dict[tuple[str, ...], tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    # form: (flags, text options, value options)
    ("add",): (
        ("--help", *_VERIFY_FLAGS), ("--title", *_VERIFY_TEXT),
        ("--after", "--goal", "--attach", "--file", "--lane", "--effort", "--model", "--max-turns", *_VERIFY_VALUES),
    ),
    ("retry",): (
        ("--help", "--fresh", "--update", *_VERIFY_FLAGS), _VERIFY_TEXT,
        ("--lane", "--file", "--attach", "--effort", "--model", "--max-turns", *_VERIFY_VALUES),
    ),
    ("verify",): (("--help",), (), ("--effort", "--lane")),
    ("ask",): (("--help", "--holds", "--closed"), ("--why",), ("--goal", "--close", "--page")),
    ("decide",): (("--help",), ("--why",), ("--goal", "--by", "--task", "--replaces")),
    ("pause",): (("--help",), (), ()),
    ("lane", "brief"): (("--help",), (), ("--file",)),
    ("gaps", "mark"): (("--help", "--all"), (), ()),
    ("goal", "add"): (("--help",), ("--why",), ()),
    ("goal", "done"): (("--help",), (), ()),
    ("goal", "drop"): (("--help",), (), ()),
    ("goal", "reopen"): (("--help",), (), ()),
}
# For each prose form: how many leading positional words are not prose (ids, a mark); the rest are prose.
_PROSE_LEADING_IDS = {
    ("add",): 0, ("retry",): 1, ("verify",): 1, ("ask",): 0, ("decide",): 0, ("pause",): 0,
    ("lane", "brief"): 1, ("gaps", "mark"): 2,
}
# `hansa goal SUB ...`: the subcommands that take prose, and their leading ids; any other takes no prose.
_GOAL_PROSE_LEADING_IDS = {"add": 0, "done": 1, "drop": 1, "reopen": 1}


def _prose_option_kind(name: str, form: tuple[str, ...] | None) -> str:
    """'flag', 'text' (a prose value) or 'value' (any other value, never prose) for one option name of one prose form,
    as argparse takes it: the exact name, else the one option the name is a start of (at least 3 characters).
    An unknown, short or ambiguous option, or one of a form without a table, counts as 'value', so the word after
    it is checked (fail closed)."""
    flags, texts, values = _PROSE_FORM_OPTIONS.get(form or (), ((), (), ()))
    known = (*flags, *texts, *values)
    if name == "-h" and "--help" in flags:
        return "flag"  # argparse's short help flag, defined on every one of these commands
    if not name.startswith("--"):
        return "value"
    matches = [o for o in known if o == name] or [o for o in known if len(name) >= 3 and o.startswith(name)]
    if len(matches) != 1:
        return "value"
    return "flag" if matches[0] in flags else "text" if matches[0] in texts else "value"


def _prose_split(rest: list[str]) -> list[str]:
    """The words of a prose-taking hansa command that are not prose: its command words, options, option values that
    are not free text (ids, choices, numbers, and the files of --file / --attach), and the leading ids each form
    takes (`retry ID`, `verify ID`, `lane brief NAME`, `gaps mark ID MARK`, `goal done|drop|reopen G`, the
    subcommand of `goal`). Every other positional word is prose, a single word as much as one with spaces: hansa
    only records it as text. A `--` ends the options as in argparse once the command (and its subcommand) is
    matched: every word after it is positional and goes through the same rule (leading ids checked, the rest prose),
    so task text may start with a dash there. A `--` before a subcommand (`hansa gaps -- mark ...`,
    `hansa goal -- add ...`) is not a prose form here: every word is kept and checked (fail closed)."""
    form = next((f for f in PROSE_HANSA_FORMS if tuple(rest[: len(f)]) == f), None)
    if form is None:
        return list(rest)
    out: list[str] = list(form)
    leading = _PROSE_LEADING_IDS.get(form, 0)
    goal = form == ("goal",)
    options_form: tuple[str, ...] | None = None if goal else form
    positional = 0
    sub_ids: int | None = None
    words = rest[len(form):]
    i, end_opts = 0, False
    while i < len(words):
        w = words[i]
        i += 1
        if not end_opts and w == "--":
            end_opts = True
            out.append(w)
            continue
        if not end_opts and w.startswith("-") and w != "-":
            name, eq, val = w.partition("=")
            kind = _prose_option_kind(name, options_form)
            out.append(name)
            if kind == "flag":
                if eq:
                    out.append(val)
                continue
            if not eq:
                if i >= len(words):
                    continue
                if words[i] == "--":
                    # argparse refuses an option whose value would be `--`: a malformed form, so every word left is
                    # kept and checked (fail closed)
                    out.extend(words[i:])
                    break
                val = words[i]
                i += 1
            if kind == "value":
                out.append(val)
            continue
        # a positional word
        if goal:
            if positional == 0 and end_opts:
                out.extend(words[i - 1:])  # `hansa goal -- SUB ...`: kept and checked (fail closed)
                break
            if positional == 0:
                out.append(w)  # the goal subcommand
                sub_ids = _GOAL_PROSE_LEADING_IDS.get(w)
                options_form = ("goal", w) if sub_ids is not None else None
                positional += 1
                continue
            if sub_ids is None or positional - 1 < sub_ids:
                out.append(w)
            positional += 1
            continue
        if positional < leading:
            out.append(w)
        positional += 1
    return out


def _is_prose_form(rest: list[str]) -> bool:
    return bool(rest) and any(tuple(rest[: len(f)]) == f for f in PROSE_HANSA_FORMS)


@dataclass(frozen=True)
class _PublishRules:
    """Claude Code's no-publish deny rules, ready to match: for a program's base name (or a pattern of one), the
    patterns of what follows it (the words after the program joined by single spaces), each with its fixed label."""
    by_program: dict
    by_pattern: tuple


_PUBLISH_RULES_CACHE: dict = {}
_BASH_RULE_RE = re.compile(r"^Bash\((.*)\)$", re.DOTALL)


def _publish_label(body: str, families: dict) -> str:
    """The fixed `<program> <verb>` label of one rule (`git push`, `gh pr merge`, `mvn deploy`, `gradle publish`):
    the rule's own words without its `*`, a build wrapper named as its tool. Never built from a command's text."""
    words = [w for w in body.removesuffix(":*").split(" ") if w and w != "*"]
    if not words:
        return "publish"
    head = words[0].rsplit("/", 1)[-1]
    verbs = [re.split(r"[*:]", w.lstrip("*:"), maxsplit=1)[0] for w in words[1:]]
    return " ".join([families.get(head, head), *(v for v in verbs if v)])


def _publish_rules() -> _PublishRules:
    """The coordinator's Claude Code deny rules for pushing and publishing (hansa/cli.py::no_publish_rules, made
    from cli.NO_PUBLISH and cli.BUILD_PUBLISH), read each time and compiled once per set of rules: there is no
    second list here, so a verb added there is refused here as well.

    Claude Code's grammar: `Bash(git push:*)` is a command that starts with those words; in any other rule a `*`
    is any text and the whole command is matched, a lone trailing ` *` matching nothing too. Here the program is
    matched by its base name (so `/usr/bin/git` and `sub/mvnw` are `git` and `mvnw`, which the rules' own
    `*/mvnw` says), any letter case, and the rest against the words after it."""
    from .. import cli  # at call time: hansa/cli.py is large and imports this package's users

    rules = tuple(cli.no_publish_rules())
    families = {p.rsplit("/", 1)[-1]: ps[0] for ps in cli.BUILD_PUBLISH for p in ps}
    key = (rules, tuple(sorted(families.items())))
    cached = _PUBLISH_RULES_CACHE.get(key)
    if cached is not None:
        return cached

    def glob(text: str) -> str:
        return ".*".join(re.escape(part) for part in text.split("*"))

    by_program: dict = {}
    by_pattern: list = []
    for rule in rules:
        m = _BASH_RULE_RE.match(rule)
        if not m:
            continue
        body = m.group(1)
        if body.endswith(":*"):
            head, _, rest = body[:-2].partition(" ")
            pattern = re.escape(rest) + r"(?:\s.*)?" if rest else r".*"
        else:
            head, _, rest = body.partition(" ")
            if rest == "*":
                pattern = r".*"
            elif rest.endswith(" *"):
                pattern = glob(rest[:-2]) + r"(?:\s.*)?"
            else:
                pattern = glob(rest)
        head = head.rsplit("/", 1)[-1].lower()
        if not head:
            continue
        entry = (re.compile(pattern, re.IGNORECASE | re.DOTALL), _publish_label(body, families))
        if any(c in head for c in "*?["):
            by_pattern.append((head, *entry))
        else:
            by_program.setdefault(head, []).append(entry)
    made = _PublishRules({k: tuple(v) for k, v in by_program.items()}, tuple(by_pattern))
    _PUBLISH_RULES_CACHE.clear()
    _PUBLISH_RULES_CACHE[key] = made
    return made


def _publish_match(words: list[str], rules: _PublishRules) -> str:
    """The label of the no-publish rule the words of one command segment match, '' if none.

    Every word is tried as the program, by its base name, with the words after it as its arguments: so the rules
    hold behind any wrapper (env, nice, timeout, xargs with or without options, sudo, find -exec), an assignment
    or a shell keyword, as well as at the segment's start. The words are tried a second time with each `=` read
    as a word break, so a verb given as an option's or a setting's value (`-c alias.p=push`, `--grep=push`)
    counts as the verb given as a word of its own does.

    A pattern that starts with `*` (any text, then the verb) is tried only at a program's first place: where it
    fails there it fails at every later one, so a long command costs one pass for each such pattern."""
    variants = [words]
    if any("=" in w for w in words):
        variants.append([part for w in words for part in w.split("=") if part])
    for variant in variants:
        text = " ".join(variant)
        tried: set[int] = set()
        at = 0
        for word in variant:
            after = min(at + len(word) + 1, len(text))  # where this word's own arguments start
            at += len(word) + 1
            base = os.path.basename(word).lower()
            found = [*rules.by_program.get(base, ()),
                     *((rx, label) for pat, rx, label in rules.by_pattern if fnmatch.fnmatchcase(base, pat))]
            for rx, label in found:
                if rx.pattern.startswith(".*"):
                    if id(rx) in tried:
                        continue
                    tried.add(id(rx))
                if rx.fullmatch(text, after):
                    return label
    return ""


def _command_texts(
    command: str, *, quoted_text: bool = True,
) -> tuple[list[tuple[str, list[tuple[str, bool]] | None]], bool]:
    """(every command text of a shell command with its tokens (`_shell_tokens`; None for a text the shell cannot
    split), whether text nested deeper than `_COMMAND_NESTING` levels was left unread).

    The texts are the command itself, then level by level what it nests: the bodies of its command substitutions
    (`$(...)` and backticks) and its quoted words that hold spaces (`sh -c 'git push'`, `eval "..."`,
    `ssh host '...'`), each also as `_dollar_quote_variants` reads it, no text twice. With `quoted_text` off the
    command's own quoted words are not followed (a reading command's patterns and file names); those of its
    command substitutions still are. A text whose substitution may end too early (a `)` in a here-document, a
    comment, a `case` pattern or an expansion such as `${x%)}`) is one that cannot be read for sure: it comes
    with None as well, so that it is read loosely, as a text the shell cannot split is (fail closed), and also as
    split. A loop, not a recursion: its depth never depends on the command."""
    read: list[tuple[str, list[tuple[str, bool]] | None]] = []
    seen: set[str] = set()
    level = [command]
    for depth in range(_COMMAND_NESTING + 1):
        deeper: list[str] = []
        for given in level:
            for text in _dollar_quote_variants(given):
                if text in seen:
                    continue
                seen.add(text)
                subs: list[tuple[int, str]] = []
                unsure: list[str] = []
                tokens = _shell_tokens(text, subs, unsure)
                if unsure and tokens is not None:
                    read.append((text, None))
                read.append((text, tokens))
                deeper.extend(body for _, body in subs)
                if "`" in text:
                    deeper.extend(text.split("`")[1::2])
                if tokens is not None and (quoted_text or depth):
                    deeper.extend(w for w, is_op in tokens if not is_op and _has_space(w))
        level = [text for text in dict.fromkeys(deeper) if text.strip() and text not in seen]
        if not level:
            return read, False
    return read, True


def _text_segments(text: str, tokens: list[tuple[str, bool]] | None) -> list[list[str]]:
    """The words of each command of one shell text, quotes removed, split at its unquoted operators and line
    breaks. A text the shell cannot split (an unclosed quote) is one segment of loosely split words."""
    if tokens is None:
        segments = [_fallback_words(text)]
    else:
        segments = [[]]
        for word, is_op in tokens:
            if is_op:
                segments.append([])
            else:
                segments[-1].append(word)
    return [seg for seg in segments if seg]


def _dollar_quote_variants(command: str) -> list[str]:
    """The command, and the command with the `$` of `$'...'` and `$"..."` quoting dropped, so that a word quoted
    that way is read as the same word quoted plainly."""
    if "$'" in command or '$"' in command:
        return [command, command.replace("$'", "'").replace('$"', '"')]
    return [command]


def _publish_refusal(command: str, *, quoted_text: bool = True) -> str:
    """The label of the no-publish rule a shell command breaks (see `_publish_rules`), '' if none.

    Each command of a chain, pipe or list is matched on its own words, quotes removed (`_publish_match`). The body
    of a command substitution is a command too, and so, with `quoted_text`, is a quoted word that holds spaces
    (`sh -c 'git push'`, `eval "..."`, `ssh host '...'`): Claude Code matches its rules on the command's text,
    so such text counts there as well (`_command_texts`). The caller turns `quoted_text` off for a command that
    only reads, whose quoted words are patterns and file names, and refuses a command nested deeper than this
    follows (`NESTING_REASON`)."""
    rules = _publish_rules()
    for text, tokens in _command_texts(command, quoted_text=quoted_text)[0]:
        for seg in _text_segments(text, tokens):
            label = _publish_match(seg, rules)
            if label:
                return label
    return ""


def _hansa_command_word(rest: list[str]) -> str:
    """hansa's command among the words after `hansa`, as hansa/cli.py's argparse finds it: the first word that is
    not an option, a --desk (or a start of it) without `=` taking the next word as its value; '' when none."""
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        is_desk, val = _desk_option(rest[i]) if rest[i].startswith("--") else (False, None)
        i += 2 if is_desk and val is None else 1
    return rest[i] if i < len(rest) else ""


def _hidden_commands() -> frozenset:
    """hansa's hidden commands, as hansa/cli.py lists them (HIDDEN_COMMANDS), read at call time like the publish rules
    (`_publish_rules`): one list, no copy here."""
    from .. import cli  # at call time: hansa/cli.py is large and imports this package's users

    return frozenset(cli.HIDDEN_COMMANDS)


def _hansa_word_refusal(rest: list[str]) -> str:
    """The floor's reason for the hansa command the words after `hansa` run, '' when it is not refused there: one that
    starts a coordinator's session (up.SESSION_STARTS) or one of hansa's hidden commands (cli.HIDDEN_COMMANDS)."""
    word = _hansa_command_word(rest).lower()
    if not word:
        return ""
    if word in HANSA_SESSION_STARTS:
        return SESSION_START_REASON
    if word in _hidden_commands():
        return HIDDEN_COMMAND_REASON
    return ""


def _starts_session(rest: list[str]) -> bool:
    """Whether the words after `hansa` run a command the floor refuses (`_hansa_word_refusal`)."""
    return bool(_hansa_word_refusal(rest))


def _session_start_match(words: list[str]) -> str:
    """The floor's reason when the words of one command segment run `hansa coordinator`, `hansa up` or a hidden
    hansa command (`_hansa_word_refusal`), '' otherwise.

    As `_publish_match` reads a program: every word is tried as the program, by its base name in any letter case,
    with the words after it as its arguments, so it holds behind a wrapper written out (env, env -u NAME, nice,
    timeout, xargs, sudo, python3 -m), an assignment or a shell keyword; and the words are tried a second time with
    each `=` read as a word break (`--desk=DIR`). Words that exist only when the command runs (a variable's value, a
    command substitution's output, what xargs reads, a script file's lines) are not here to read."""
    variants = [words]
    if any("=" in w for w in words):
        variants.append([part for w in words for part in w.split("=") if part])
    for variant in variants:
        for i, word in enumerate(variant):
            if os.path.basename(word).lower() == "hansa":
                why = _hansa_word_refusal(variant[i + 1:])
                if why:
                    return why
    return ""


def _session_start_refusal(command: str) -> str:
    """The floor's reason when a shell command runs `hansa coordinator`, `hansa up` or a hidden hansa command, ''
    otherwise; read the way `_publish_refusal` reads a push: each command of a chain, pipe or list, the body of a
    command substitution and quoted command text (`sh -c 'hansa up'`), quotes and backslashes removed. One plain
    hansa command is judged by its own command word only, so its task text (`hansa add lane 'then hansa up'`) is not
    a command; a plain reading command's quoted words are patterns and file names, as for a push."""
    rest = _hansa_rest(command)
    if rest is not None:
        return _hansa_word_refusal(rest)
    for text, tokens in _command_texts(command, quoted_text=not _only_reads(command))[0]:
        for seg in _text_segments(text, tokens):
            why = _session_start_match(seg)
            if why:
                return why
    return ""


def _only_reads(command: str) -> bool:
    """Whether a command is one plain reading command (grep, rg, cat, ...: hansa/helper_bash.py), with nothing
    chained, expanded or run by it."""
    words = _plain_words(command)
    return bool(words) and words[0] in helper_bash.READERS and not helper_bash.refusal(command)


# Printing the environment is hard-denied for every role on every kind of turn: a dump of the agent's environment,
# or of another process's, would put what it holds into the transcript that goes to the model's provider. The
# agents' environment keeps few names (coord_antigravity.AGENT_ENV_NAMES); this keeps the rest of a dump from the
# transcript too. One variable used by name in a command (`echo "$HOME"`, `cd "$TMPDIR"`) is no dump.
ENV_PRINT_REASON = (
    "command prints the environment (env or printenv, export -p, declare -p or -x, set with no arguments, ps e, "
    "/proc/<pid>/environ), whose keys and tokens would go into the transcript; use the one variable a command "
    "needs inside that command instead"
)
# Programs that print the environment, by their base name in any letter case. printenv prints with or without a name
# and is refused wherever it is a word of a command, as a push is (also a setting's value: `-c core.pager=printenv`);
# so is ps with its environment option (`_ps_shows_environment`). env prints only when it runs no program
# (`_env_runs`), and is read only where a command runs (`_segment_prints`): a word `env` elsewhere is a name (`cd env`,
# `python3 -m venv env`, `git grep env`, `hansa lane set L env ...`).
_PRINTENV_PROGRAMS = frozenset({"printenv", "gprintenv"})
_ENV_PROGRAMS = frozenset({"env", "genv"})
_ENV_VALUE_SHORT = "uCPa"  # env's short options that take a value (-u NAME, -C DIR, -P PATH, -a NAME)
_ENV_VALUE_LONG = ("--unset", "--chdir", "--argv0")
# Programs that run a command they are given. Behind one, the program it runs counts, found after the wrapper's own
# options and arguments (`_WRAPPER_OPTIONS`); where those cannot be read with certainty (an option not listed there,
# or a wrapper with no entry: time, whose forms differ between the shell's keyword and the programs, and watch, which
# hands its words to a shell as one text), every word after the wrapper is read as a command that may run. find runs
# one only after -exec, -execdir, -ok or -okdir; busybox runs the applet its first word names.
_COMMAND_WRAPPERS = frozenset({"sudo", "doas", "nice", "nohup", "timeout", "gtimeout", "stdbuf", "ionice", "setsid",
                               "time", "xargs", "env", "genv", "watch", "chroot", "flock", "caffeinate", "busybox"})


class _WrapperOptions(NamedTuple):
    """A wrapper's own options as getopt reads them, up to the first word that is not one: short option letters
    that take no value, short letters that take one (the rest of the word, else the next word), short letters whose
    value can only be attached (xargs' `-i{}`), short letters that may or may not take the next word (sudo's `-h`,
    help alone and a host before other words: read with certainty only with the value attached, `-hHOST`), long
    options without and with a value (`--name VALUE` or `--name=VALUE`), and how many words the wrapper takes before
    the program (timeout's duration, chroot's folder, flock's lock file)."""
    flags: str = ""
    valued: str = ""
    attached: str = ""
    uncertain: str = ""
    long_flags: frozenset[str] = frozenset()
    long_valued: frozenset[str] = frozenset()
    operands: int = 0


_HELP = frozenset({"--help", "--version"})
_TIMEOUT_OPTIONS = _WrapperOptions(
    flags="fpv", valued="ks", long_flags=_HELP | {"--foreground", "--preserve-status", "--verbose"},
    long_valued=frozenset({"--kill-after", "--signal"}), operands=1)
_ENV_OPTIONS = _WrapperOptions(
    flags="0iv", valued="uCPaS",
    long_flags=_HELP | {"--ignore-environment", "--null", "--debug", "--list-signal-handling", "--block-signal",
                        "--default-signal", "--ignore-signal"},
    long_valued=frozenset({"--unset", "--chdir", "--split-string", "--argv0"}))
# `--host` is left out of sudo's, and `-h` is uncertain there: whether it takes the next word is not certain (its
# manual gives both `-h` alone for help and `-h host`), so a wrapper written so reads every word
_WRAPPER_OPTIONS: dict[str, _WrapperOptions] = {
    "sudo": _WrapperOptions(
        flags="AbBEeHiKklnNPSsVv", valued="aCcDgpRrTtUu", uncertain="h",
        long_flags=_HELP | {"--askpass", "--background", "--bell", "--preserve-env", "--edit", "--set-home",
                            "--login", "--remove-timestamp", "--reset-timestamp", "--list", "--non-interactive",
                            "--preserve-groups", "--stdin", "--shell", "--validate", "--no-update"},
        long_valued=frozenset({"--auth-type", "--close-from", "--chdir", "--group", "--prompt", "--chroot", "--role",
                               "--type", "--command-timeout", "--other-user", "--user", "--login-class"})),
    "doas": _WrapperOptions(flags="Lns", valued="aCu"),
    "nice": _WrapperOptions(valued="n", long_flags=_HELP, long_valued=frozenset({"--adjustment"})),
    "nohup": _WrapperOptions(long_flags=_HELP),
    "timeout": _TIMEOUT_OPTIONS,
    "gtimeout": _TIMEOUT_OPTIONS,
    "stdbuf": _WrapperOptions(valued="ioe", long_flags=_HELP, long_valued=frozenset({"--input", "--output", "--error"})),
    "ionice": _WrapperOptions(flags="t", valued="cnpPu", long_flags=_HELP | {"--ignore"},
                              long_valued=frozenset({"--class", "--classdata", "--pid", "--pgid", "--uid"})),
    "setsid": _WrapperOptions(flags="cfw", long_flags=_HELP | {"--ctty", "--fork", "--wait"}),
    "chroot": _WrapperOptions(valued="ugG", long_flags=_HELP | {"--skip-chdir"},
                              long_valued=frozenset({"--userspec", "--groups"}), operands=1),
    "flock": _WrapperOptions(
        flags="sexnoFu", valued="wE",
        long_flags=_HELP | {"--shared", "--exclusive", "--unlock", "--nonblock", "--nb", "--close", "--no-fork",
                            "--verbose"},
        long_valued=frozenset({"--wait", "--timeout", "--conflict-exit-code"}), operands=1),
    "caffeinate": _WrapperOptions(flags="dimsu", valued="tw"),
    "busybox": _WrapperOptions(),
    "xargs": _WrapperOptions(
        flags="0oprtx", valued="adEILnPsJRS", attached="eil",
        long_flags=_HELP | {"--null", "--no-run-if-empty", "--verbose", "--interactive", "--open-tty", "--exit",
                            "--show-limits", "--eof", "--replace", "--max-lines"},
        long_valued=frozenset({"--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars",
                               "--process-slot-var"})),
    "env": _ENV_OPTIONS,
    "genv": _ENV_OPTIONS,
}
# Wrappers that take NAME=value assignments between their options and the program (`_wrapper_assigns`)
_ASSIGNING_WRAPPERS = frozenset({"sudo", "env", "genv"})
_FIND_RUNS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
# npm's run command and its aliases: `npm run env` runs npm's own env script, which prints the environment
_NPM_RUN = frozenset({"run", "run-script", "rum", "urn"})
# ps's short options that take a value: with a dash (-o FORMAT, -p PIDS, -U USER, ...) and without one (BSD's o, p)
_PS_VALUE_SHORT = "CDGgOopqstUu"
_PS_VALUE_BSD = "OopktU"
_PS_VALUE_LONG = frozenset({"--format", "--sort", "--pid", "--ppid", "--sid", "--tty", "--user", "--User",
                            "--group", "--Group", "--cols", "--columns", "--width", "--rows", "--lines"})
# Shell builtins that print the environment; a builtin runs only as a command's own word, never behind a program
# (sudo or env cannot run one), so they are read only where the shell runs a command (`_command_word_at`).
_PRINTING_BUILTINS = frozenset({"set", "export", "declare", "typeset"})
# Shell keywords a command word can follow; `function NAME` comes before a function's body as well
_COMMAND_KEYWORDS = frozenset({"!", "{", "if", "then", "else", "elif", "while", "until", "do", "coproc"})
# Builtins that run the word after them, after their own options: command (not with -v or -V, which only look a name
# up), builtin, exec (`exec -a NAME`) and time. eval runs its words as a script, and trap its action
# (`_segment_prints`).
_RUNNING_BUILTINS = frozenset({"command", "builtin", "exec", "time"})
_SHELL_PROGRAMS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash"})
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=.*", re.DOTALL)
# A redirection operator as `_shell_tokens` gives it (a descriptor number before it dropped): the word after it is
# the redirection's target, not a command, and the command goes on after that word.
_REDIRECT_OP_RE = re.compile(r"<<<|<<|<>|<&|>&|>>|>\||&>>|&>|<|>")
# The shell's operators, longest first: a run of operator characters is split into them from the left, as the shell
# reads it (`true;>x` is `;` then `>`, `a&&>x` is `&&` then `>`).
_SHELL_OPERATORS = ("&>>", "<<<", ";;&", "&&", "||", ";;", ";&", "|&", "<<", "<>", "<&", ">&", ">>", ">|", "&>",
                    ";", "|", "&", "(", ")", "<", ">")


def _env_runs(args: list[str]) -> tuple[bool, list[str]]:
    """What `env` does with these arguments: (whether it prints the environment, the command text it runs with
    `-S TEXT` or `--split-string=TEXT`). It prints when it runs no program after its options and NAME=value
    assignments; a lone `;` ends its arguments (`find . -exec env \\;`)."""
    i = 0
    while i < len(args):
        w = args[i]
        if w == ";":
            break
        if w.startswith("--"):
            if w.startswith("--split-string"):
                _, eq, value = w.partition("=")
                text = value if eq else (args[i + 1] if i + 1 < len(args) else "")
                return False, [text] if text else []
            i += 2 if w in _ENV_VALUE_LONG else 1
            continue
        if w.startswith("-") and len(w) > 1:
            step = 1
            for k, ch in enumerate(w[1:]):  # read as getopt reads a cluster: a value letter takes the rest
                if ch == "S":
                    text = w[k + 2:] or (args[i + 1] if i + 1 < len(args) else "")
                    return False, [text] if text else []
                if ch in _ENV_VALUE_SHORT:
                    step = 2 if k == len(w) - 2 else 1  # -u NAME; -uNAME has its value attached
                    break
            i += step
            continue
        if w == "-" or "=" in w:
            i += 1
            continue
        return False, []  # a program to run
    return True, []


def _ps_shows_environment(args: list[str]) -> bool:
    """Whether `ps` with these arguments shows processes' environments: `e` among BSD-style options written without
    a dash (`ps e`, `ps eww`, `ps auxe`) or `-E` (macOS). An option's value (`-o user`, `axo etime`) is not read."""
    i = 0
    while i < len(args):
        w = args[i]
        if w.startswith("--"):
            i += 2 if w in _PS_VALUE_LONG else 1
            continue
        if w.startswith("-") and len(w) > 1:
            letters, value_letters, shown = w[1:], _PS_VALUE_SHORT, "E"
        elif w[:1].isalpha():
            letters, value_letters, shown = w, _PS_VALUE_BSD, "e"
        else:
            i += 1
            continue
        step = 1
        for k, ch in enumerate(letters):
            if ch == shown:
                return True
            if ch in value_letters:
                step = 2 if k == len(letters) - 1 else 1  # the value is the next word, or the rest of this one
                break
        i += step
    return False


def _builtin_prints(name: str, args: list[str]) -> bool:
    """Whether a printing builtin (`_PRINTING_BUILTINS`) prints variables with these arguments: `set` with none;
    `export`, `declare` and `typeset` with `-p` (or zsh's `-m` pattern) among their options or with no name. With
    `-f` or `-F` they print functions, not variables (`declare -f`, `typeset -f`)."""
    if name == "set":
        return not args
    names = printing = False
    i = 0
    while i < len(args):
        w = args[i]
        if w == "--":
            names = names or i + 1 < len(args)
            break
        if w[:1] in "-+" and len(w) > 1:
            if not w.startswith("--") and set(w[1:]) & {"f", "F"}:
                return False
            printing = printing or (w[:1] == "-" and not w.startswith("--") and bool(set(w[1:]) & {"p", "m"}))
        else:
            names = True
        i += 1
    return printing or not names


def _command_word_at(words: list[str]) -> tuple[int, bool]:
    """(the index of the word the shell runs as the command of one command's words, -1 when it runs none; whether
    `time` came before it). NAME=value assignments, shell keywords, `function NAME` and the builtins that run the
    next word (`_RUNNING_BUILTINS`, with their own options) come before it; `command -v NAME` only looks NAME up."""
    k, owner, timed = 0, "", False
    while k < len(words):
        w = words[k]
        if w == "function" and not owner:
            k += 2  # `function NAME { ...`: the body's first command follows the name (and `{`)
            continue
        if owner and w == "--":
            owner, k = "", k + 1
            continue
        if owner and w.startswith("-") and len(w) > 1:
            if owner == "command" and set(w[1:]) & {"v", "V"}:
                return -1, timed
            k += 2 if owner == "exec" and w == "-a" else 1
            continue
        if w in _RUNNING_BUILTINS:
            owner, timed, k = w, timed or w == "time", k + 1
            continue
        if w in _COMMAND_KEYWORDS or _ASSIGNMENT_RE.fullmatch(w):
            owner, k = "", k + 1
            continue
        break
    return (k if k < len(words) else -1), timed


def _shell_script(args: list[str]) -> str | None:
    """The script a shell (`_SHELL_PROGRAMS`) runs with these arguments: the first word after its options when
    they hold `-c` (`bash -c set`, `sh -lc 'export -p'`); None when it runs none from its arguments."""
    j, runs = 0, False
    while j < len(args):
        x = args[j]
        if x in ("-o", "+o", "-O", "+O"):
            j += 2
            continue
        if x == "--":
            j += 1
            break
        if x[:1] in "-+" and len(x) > 1:
            runs = runs or (x[:1] == "-" and not x.startswith("--") and "c" in x[1:])
            j += 1
            continue
        break
    return args[j] if runs and j < len(args) else None


def _wrapper_assigns(prog: str, word: str) -> bool:
    """Whether a wrapper that takes assignments (`_ASSIGNING_WRAPPERS`) reads this word as NAME=value rather than as
    its program: env takes every word holding `=` (`env 1=x prog`, `env 'A B=1' prog`), sudo every one that does not
    start with `/`."""
    if prog == "sudo":
        return "=" in word and not word.startswith("/")
    return "=" in word


def _wrapper_program_at(prog: str, args: list[str]) -> tuple[int | None, list[str]]:
    """(the index in `args` of the program a wrapper (`_COMMAND_WRAPPERS`) runs, -1 when it runs none, None when its
    options cannot be read with certainty (`_WRAPPER_OPTIONS`); the command text it runs as a script: flock's
    `-c TEXT` after its lock file). Options end at `--` or at the first word that is not one, as getopt reads a
    wrapper's options; nice also takes its old `-N` form, and sudo and env NAME=value assignments
    (`_wrapper_assigns`): sudo among its options as well, as its own parser reads them."""
    spec = _WRAPPER_OPTIONS.get(prog)
    if spec is None:
        return None, []
    i = 0
    while i < len(args):
        w = args[i]
        if w == "--":
            i += 1
            break
        if prog == "nice" and re.fullmatch(r"--?\d+", w):
            i += 1
            continue
        if w.startswith("--"):
            name, eq, _ = w.partition("=")
            if name in spec.long_valued:
                i += 1 if eq else 2
            elif name in spec.long_flags:
                i += 1
            else:
                return None, []
            continue
        if w.startswith("-") and len(w) > 1:
            step = 1
            for pos, ch in enumerate(w[1:]):
                if ch in spec.valued:
                    step = 2 if pos == len(w) - 2 else 1  # the value is the next word, or the rest of this one
                    break
                if ch in spec.attached:
                    break  # its value, if any, is the rest of this word
                if ch in spec.uncertain:
                    if pos == len(w) - 2:
                        return None, []  # whether the next word is its value is not certain
                    break
                if ch not in spec.flags:
                    return None, []
            i += step
            continue
        if prog in ("env", "genv") and w == "-" or prog == "sudo" and _wrapper_assigns(prog, w):
            i += 1
            continue
        break
    if prog in _ASSIGNING_WRAPPERS:
        while i < len(args) and _wrapper_assigns(prog, args[i]):
            i += 1
    i += spec.operands
    if prog == "flock" and i < len(args) and args[i] in ("-c", "--command"):
        return -1, args[i + 1:i + 2]
    return (i if i < len(args) else -1), []


def _run_positions(words: list[str], k: int) -> list[int]:
    """The indexes of the words of one command that run as programs, starting from its command word `k`. Behind a
    wrapper, the program it runs (`_wrapper_program_at`), and so on through wrappers in a row; every word after a
    wrapper whose options cannot be read with certainty, after find's first -exec (-execdir, -ok, -okdir), and after
    the shell's `time`."""
    positions: list[int] = []
    p = k
    while 0 <= p < len(words):
        positions.append(p)
        prog, args = os.path.basename(words[p]).lower(), words[p + 1:]
        if prog in _COMMAND_WRAPPERS:
            at, _ = _wrapper_program_at(prog, args)
            if at is None:
                positions.extend(range(p + 1, len(words)))
                break
            p = p + 1 + at if at >= 0 else -1
            continue
        if prog == "find":
            runs = next((j for j in range(p + 1, len(words)) if words[j].lower() in _FIND_RUNS), None)
            if runs is not None:
                positions.extend(range(runs + 1, len(words)))
        break
    return positions


def _flock_texts(args: list[str]) -> list[str]:
    """The command text flock runs with these arguments as a script (`flock FILE -c TEXT`). Where its options cannot
    be read with certainty, the word after every `-c` or `--command` (fail closed)."""
    at, texts = _wrapper_program_at("flock", args)
    if at is not None:
        return texts
    return [args[j + 1] for j in range(len(args) - 1) if args[j] in ("-c", "--command")]


def _trap_action(args: list[str]) -> str | None:
    """The command text `trap` runs with these arguments: its first word after its options (`trap 'cmd' EXIT`)."""
    j = 0
    while j < len(args) and args[j].startswith("-") and len(args[j]) > 1:
        j += 1
        if args[j - 1] == "--":
            break
    return args[j] if j < len(args) else None


def _npm_runs_env(args: list[str]) -> bool:
    """Whether npm with these arguments runs its own `env` script (`npm run env`), which prints the environment."""
    for j, w in enumerate(args):
        if w in _NPM_RUN:
            named = [x for x in args[j + 1:] if not x.startswith("-")]
            return bool(named) and named[0] == "env"
    return False


def _segment_prints(
    words: list[str], *, loose: bool = False, here_strings: Iterable[str] = (),
) -> tuple[bool, list[str]]:
    """(whether one command's words print the environment, the command texts it runs as scripts: a shell's `-c`
    script, the command's here-strings when a shell program, `.` or `source` reads them (`bash <<< TEXT`,
    `. /dev/stdin <<< TEXT`), eval's words, trap's action, `env -S` text and flock's `-c` text).

    printenv, and ps with its environment option, count at any word (with each `=` also read as a word break for
    printenv, as for a push). env, a shell program and `npm run env` count only where a command runs: the command
    word (`_command_word_at`) and, behind a command-running wrapper, the program it runs (`_run_positions`). A
    printing builtin counts as the command word. `loose`: the words of a text the shell cannot split, where every
    word counts as a command word (fail closed)."""
    variants = [words]
    if any("=" in w for w in words):
        variants.append([part for w in words for part in w.split("=") if part])
    if any(os.path.basename(w).lower() in _PRINTENV_PROGRAMS for v in variants for w in v):
        return True, []
    for i, w in enumerate(words):
        if os.path.basename(w).lower() == "ps" and _ps_shows_environment(words[i + 1:]):
            return True, []
    scripts: list[str] = []
    k, timed = _command_word_at(words)
    if loose:
        positions: Iterable[int] = range(len(words))
    elif k < 0:
        positions = ()
    else:
        name = words[k].lower()
        if name in _PRINTING_BUILTINS and _builtin_prints(name, words[k + 1:]):
            return True, []
        if name == "eval":
            scripts.append(" ".join(words[k + 1:]))
        elif name == "trap":
            action = _trap_action(words[k + 1:])
            if action is not None:
                scripts.append(action)
        elif name in (".", "source"):
            scripts.extend(here_strings)  # the file it reads may be the here-string (`. /dev/stdin <<< TEXT`)
        positions = range(k, len(words)) if timed else _run_positions(words, k)
    for i in positions:
        prog, args = os.path.basename(words[i]).lower(), words[i + 1:]
        if prog in _ENV_PROGRAMS:
            prints, texts = _env_runs(args)
            if prints:
                return True, []
            scripts.extend(texts)
        elif prog in _SHELL_PROGRAMS:
            script = _shell_script(args)
            if script is not None:
                scripts.append(script)
            scripts.extend(here_strings)  # a shell reads a here-string fed to it as a script
        elif prog == "flock":
            scripts.extend(_flock_texts(args))
        elif prog == "npm" and _npm_runs_env(args):
            return True, []
    return False, scripts


def _split_operators(run: str) -> list[str]:
    """One run of operator characters as `_shell_tokens` gives it, split into the shell's operators from the left,
    longest first (`_SHELL_OPERATORS`): `;>` is a separator and a redirection, `<(` a redirection sign and `(`."""
    out: list[str] = []
    i = 0
    while i < len(run):
        op = next((o for o in _SHELL_OPERATORS if run.startswith(o, i)), run[i])
        out.append(op)
        i += len(op)
    return out


def _run_segments(
    text: str, tokens: list[tuple[str, bool]] | None,
) -> tuple[list[tuple[list[str], list[str]]], list[str]]:
    """(each command of one shell text: its words and its here-strings' texts; the targets of its redirections).
    A redirection's target is not a command (`echo x > env`) and the command goes on after it; any other operator
    (`;`, `|`, `&&`, `(`, a process substitution's `<(`) starts a new command. Operators written together are told
    apart first (`_split_operators`), so `true;>x env` is a new command whose first word is a redirection target.
    A text the shell cannot split is one command of loosely split words."""
    if tokens is None:
        return [(_fallback_words(text), [])], []
    segments: list[tuple[list[str], list[str]]] = [([], [])]
    targets: list[str] = []
    target_op = ""
    for word, is_op in tokens:
        if is_op:
            for op in _split_operators(word):
                target_op = op if _REDIRECT_OP_RE.fullmatch(op) else ""
                if not target_op:
                    segments.append(([], []))
            continue
        if target_op:
            targets.append(word)
            if target_op == "<<<":
                segments[-1][1].append(word)
            target_op = ""
            continue
        segments[-1][0].append(word)
    return [seg for seg in segments if seg[0]], targets


def _backtick_bodies(text: str) -> list[str]:
    """The bodies of a shell text's backtick command substitutions: unquoted or in double quotes, never in single
    quotes or escaped with a backslash. One left open runs to the text's end."""
    out: list[str] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        c = text[i]
        if quote == "'":
            quote = "" if c == "'" else quote
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if c == "'" and not quote:
            quote = "'"
        elif c == '"':
            quote = "" if quote == '"' else '"'
        elif c == "`":
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            out.append(text[i + 1:j])
            i = j + 1
            continue
        i += 1
    return out


_PATH_PIECE_BREAK = re.compile(r"[\s'\"`()<>=,;:{}|&@]+")


def _glob_names(part: str, name: str) -> bool:
    """Whether one path component is `name`, or a glob pattern that matches it."""
    part = part.lower()
    return part == name or (any(c in part for c in "*?[") and fnmatch.fnmatchcase(name, part))


def _proc_environ_read(words: list[str], cwd: Path) -> bool:
    """Whether a command's words name a process's environment file (`/proc/<pid>/environ`, `/proc/self/environ`,
    `/proc/*/environ`): a path through a `proc` folder (or a working folder under /proc) and a path part that is
    or matches `environ`, in one word or two (`cd /proc/self && cat environ`)."""
    in_proc = os.path.normpath(str(cwd)).split(os.sep)[1:2] == ["proc"]
    environ = False
    # each word, and each path-shaped piece of it (`open('/proc/self/environ')`, `--file=/proc/1/environ`)
    pieces = [p for w in words for p in dict.fromkeys((w, *_PATH_PIECE_BREAK.split(w))) if p]
    for w in pieces:
        parts = [p for p in re.split(r"[/\\]+", w) if p not in ("", ".")]
        if not parts:
            continue
        has_sep = "/" in w or "\\" in w
        for k, part in enumerate(parts):
            if has_sep and _glob_names(part, "proc"):
                in_proc = True
                if any(_glob_names(q, "environ") for q in parts[k + 1:]):
                    return True
        environ = environ or any(_glob_names(q, "environ") for q in parts)
    return in_proc and environ


def _env_print_refusal(command: str, cwd: Path) -> str:
    """ENV_PRINT_REASON when a shell command prints the environment, '' otherwise.

    Each command of a chain, pipe or list is read on its own words, quotes and backslashes removed
    (`_segment_prints`), and so is the text the shell runs inside it: the body of a command substitution (`$(...)`,
    also in double quotes, and backticks outside single quotes), a shell's `-c` script, a here-string fed to a shell
    program (`bash <<< TEXT`), eval's words, trap's action, `env -S` text and flock's `-c` text. Other quoted text
    (a here-string fed to any other program included) is data, never read as commands (`hansa add "...env..."`). A plain hansa command's words
    are hansa's own, and a plain reading command's are patterns and file names (`grep printenv notes/`): those are
    not programs, though a path to /proc/<pid>/environ still counts. Text nested deeper than `_COMMAND_NESTING`
    levels is refused (`NESTING_REASON`)."""
    if _hansa_rest(command) is not None:
        return ""
    reads_only = _only_reads(command)
    all_words: list[str] = []
    seen: set[str] = set()
    level = [command]
    for _depth in range(_COMMAND_NESTING + 1):
        deeper: list[str] = []
        for given in level:
            for text in _dollar_quote_variants(given):
                if text in seen:
                    continue
                seen.add(text)
                subs: list[tuple[int, str]] = []
                tokens = _shell_tokens(text, subs)
                deeper.extend(body for _, body in subs)
                deeper.extend(_backtick_bodies(text))
                segments, targets = _run_segments(text, tokens)
                all_words.extend(targets)
                for seg, here_strings in segments:
                    all_words.extend(seg)
                    if reads_only:
                        continue
                    prints, scripts = _segment_prints(seg, loose=tokens is None, here_strings=here_strings)
                    if prints:
                        return ENV_PRINT_REASON
                    deeper.extend(scripts)
        level = [text for text in dict.fromkeys(deeper) if text.strip() and text not in seen]
        if not level:
            break
    else:
        return NESTING_REASON
    return ENV_PRINT_REASON if _proc_environ_read(all_words, cwd) else ""


def _command_refusal(
    command: str,
    cwd: Path,
    *,
    no_read_roots: list[Path],
    homes: list[Path],
    hard: list[tuple[str, str]],
    allowed: list[str],
    desk_root: Path | None = None,
) -> str:
    """Hard-floor refusal for one shell command; '' if clear.

    A plain `hansa` command that takes prose (task text, notes, reasons) is inspected without its prose words, so
    a protected file name quoted there is not mistaken for an action; that includes a form with leading
    `--desk DIR` options naming this desk (`desk_root`), never one naming another desk. Every other command
    is inspected whole, as before, and word by word; a command the shell cannot split is inspected by its
    whitespace/delimiter-split tokens instead (fail closed).

    Pushing and publishing are refused by the Claude Code coordinator's own deny rules (`_publish_refusal`), in
    every command but a plain hansa command on this desk, whose words are hansa's to read, not the shell's. Such
    a command (a plain hansa command on another desk included) that nests quoted or substituted command text
    deeper than it is read is refused as well (`NESTING_REASON`). `hansa coordinator`, `hansa up` and hansa's
    hidden commands are refused in every command, plain or not (`_session_start_refusal`). A command, or its
    working folder, holding a NUL byte is refused before anything else (`NUL_REASON`): no check here can read it
    as the shell would."""
    if "\x00" in command or "\x00" in str(cwd):
        return NUL_REASON
    rest = _hansa_rest(command)
    if rest is not None and any(w.startswith("--") and _desk_option(w)[0] for w in rest):
        pinned, desk_ok = _pin_desk(rest, cwd=cwd, desk_root=desk_root)
        rest = pinned if desk_ok else None  # another (or a malformed) desk never gets the prose exemption
    if rest is not None and _is_prose_form(rest):
        words = ["hansa", *_prose_split(rest)]
        inspected = " ".join(words)
    else:
        parsed = _shell_words(command)
        words = parsed if parsed is not None else _fallback_words(command)
        inspected = command
    if PROTECTED_ARG_RE.search(inspected):
        return "command references protected agent, hook, secret, or reviewer configuration"
    if HOME_CREDENTIAL_ARG_RE.search(inspected):
        return "command references a home credential folder"
    if DESTRUCTIVE_CMD_RE.search(inspected):
        return "command matches destructive system pattern"
    # Pushing and publishing, as the Claude Code coordinator's deny rules define them. A plain hansa command on
    # this desk is hansa's own (its words are task text, lanes, ids and options, judged by the hansa allow-list);
    # any other command, a hansa command on another desk or inside a chain included, is matched whole.
    if rest is None:
        # First, whether the command can be read to its end at all: one nested deeper than the readers follow
        # (this one, the lane write guard, the release check) is refused here, before any of them reads it.
        if _command_texts(command)[1]:
            return NESTING_REASON
        label = _publish_refusal(command, quoted_text=not _only_reads(command))
        if label:
            return f"publish/push command blocked by Hansa shell boundary ({label}); use `hansa release`"
    # Starting a coordinator's session (`hansa coordinator`, `hansa up`) or a hidden hansa command: for every
    # command, a plain hansa command by its own command word, any other read as a push is.
    started = _session_start_refusal(command)
    if started:
        return started
    # Printing the environment, for every command but a plain hansa command, where the shell runs it.
    printed = _env_print_refusal(command, cwd)
    if printed:
        return printed

    reader = _reader_scope(command, cwd, homes=homes, hard=hard, allowed=allowed, no_read_roots=no_read_roots)
    if reader is not None:
        if reader.refusal:
            return f"command reads {reader.refusal}"
        return ""
    # Any other command: its working folder and EVERY word (a bare file or folder name, a symlink in the working
    # folder, a name with spaces, an option's value) must stay clear of protected and no-read paths.
    why = _is_protected_path(str(cwd), cwd, no_read_roots, hard_roots=hard)
    if why:
        return f"command runs in {why}"
    # No option-state tracking (`--`, segment boundaries): the shell's words lose newlines and an unparseable
    # command's fallback tokens lose separators, so every word yields all its candidates, unconditionally.
    for w in words:
        if _is_operator(w):
            continue
        for cand in _word_path_candidates(w):
            why = _candidate_refusal(cand, cwd, no_read_roots=no_read_roots, homes=homes, hard=hard)
            if why:
                return f"command references {why}"
    return ""


def _fallback_words(command: str) -> list[str]:
    """Tokens of a command the shell cannot split: split on whitespace and shell delimiters, each also with its
    quote characters removed, so a protected name in it is still checked. Each token once, where it first appears;
    the cost grows with the command's length only (a text holding a `$(` that is never closed comes here whole)."""
    out: dict[str, None] = {}
    for tok in re.split(r"[\s;&|()<>`]+", command):
        for t in (tok, tok.replace("'", "").replace('"', "")):
            if t:
                out.setdefault(t)
    return list(out)


def _word_path_candidates(word: str) -> list[str]:
    """The strings of one shell word that may name a path, taken unconditionally (fail closed, wherever the word is):
    the word itself (a bare or dash-prefixed file or symlink name); with `=`, the value after the first and after the
    last `=` (`--out=file`, `of=file`); for a single-dash word, the value stuck to its short option (`-ofile`); and
    for a dash word holding `/` or `~`, the part from the first of them (a clustered `-rf/dir/file`)."""
    out = [word]
    if "=" in word:
        out.append(word.partition("=")[2])
        out.append(word.rpartition("=")[2])
    if word.startswith("-") and not word.startswith("--") and len(word) > 2:
        out.append(word[2:])
    if word.startswith("-"):
        marks = [k for k in (word.find("/"), word.find("~")) if k >= 0]
        if marks:
            out.append(word[min(marks):])
    return [c for c in dict.fromkeys(out) if c]


def _candidate_refusal(
    cand: str, cwd: Path, *, no_read_roots: list[Path], homes: list[Path], hard: list[tuple[str, str]],
) -> str:
    """The protected / no-read label one path candidate reaches ('' if clear); a glob also by its pattern and its
    matches, and refused when it reaches more than the floor looks at (`GLOB_TOO_WIDE`)."""
    for expanded in _expand_home(cand, homes):
        why = _is_protected_path(expanded, cwd, no_read_roots, hard_roots=hard)
        if why:
            return why
        if any(c in expanded for c in "*?["):
            # the roots are real paths: the pattern is compared normalized and with its fixed leading folders
            # resolved, and expanded as written (`_glob_forms`)
            base, forms = _glob_forms(expanded, cwd)
            for pattern in forms:
                why = _glob_reaches(pattern, hard)
                if why:
                    return why
            try:
                matches = _glob_including_hidden(base)
            except _GlobTooWide:
                return GLOB_TOO_WIDE
            except (OSError, ValueError, re.error):
                matches = []
            for m in matches:
                why = _is_protected_path(m, cwd, no_read_roots, hard_roots=hard)
                if why:
                    return why
    return ""


def _command_cwd(raw: str, cwd: Path, homes: list[Path]) -> Path:
    """A command's working folder as written, joined to the call's: not normalized, as the system resolves each link
    before a `..` that follows it (`link/..`); the protected-path checks look at both readings (`_resolve_chain`)."""
    if not raw:
        return cwd
    expanded = _expand_home(raw, homes)[0]
    return Path(expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded))


# The coordinator's read-only view of the desk's own settings.json (as Claude Code's coordinator has: hansa/cli.py
# `permissions` denies only Edit on it); writes stay on the hard floor.
DESK_SETTINGS_READ_TOOLS = frozenset({"read_file", "view_file"})
DESK_SETTINGS_FILE = "settings.json"
# The desk's own instruction files the Principal may have the coordinator edit (Tier-2 review, then /approve).
DESK_INSTRUCTION_FILES = frozenset({"CLAUDE.md", "AGENTS.md"})


def _desk_top_file(raw: str, cwd: Path, desk_root: Path | None, names: frozenset[str], *, must_exist: bool) -> bool:
    """Whether `raw` names exactly one of `names` directly in the desk root: the exact file name (case as written),
    no `..` or `~`, not a symlink, its folder resolving to the desk root, and (when present) a regular file with one
    link. A desk root whose own path holds a protected name never qualifies."""
    if desk_root is None or not isinstance(raw, str) or not raw or "\x00" in raw or raw.startswith("~"):
        return False
    if any(seg == ".." for seg in re.split(r"[/\\]+", raw)):
        return False
    root = os.path.normpath(str(desk_root))
    if PROTECTED_PATH_RE.search(root) or PROTECTED_PATH_RE.search(_real(root)):
        return False
    full = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(str(cwd), raw))
    if os.path.basename(full) not in names or _real(os.path.dirname(full)) != _real(root):
        return False
    try:
        st = os.lstat(full)
    except FileNotFoundError:
        return not must_exist
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _roots_clear(raw: str, cwd: Path, nr: list[Path], hard: list[tuple[str, str]]) -> bool:
    """Whether a path stays clear of every no-read root and home credential folder (names not checked)."""
    return not _is_protected_path(raw, cwd, nr, hard_roots=hard, check_names=False)


def desk_instruction_edit(
    tool_name: str,
    args: dict[str, Any],
    *,
    cwd: Path,
    desk_root: Path | None,
    authorized_repos: list[Path] | None = None,
    no_read_roots: list[Path] | None = None,
    agy_home: Path | str | None = None,
) -> bool:
    """Whether a file-editing call targets only the desk's own CLAUDE.md / AGENTS.md (directly in the desk root),
    with every path argument recognizable, outside the lane repositories and clear of no-read and credential roots.

    Such an edit is still hard-denied on any non-Principal turn; on a Principal turn it goes to Tier-2 review
    (never cached) instead of the hard floor, and a soft denial there can be lifted once with `/approve`."""
    if (tool_name or "").lower() not in WRITE_EDIT_TOOLS or desk_root is None:
        return False
    targets, unclear = _path_args(tool_name, args, include_cwd=False)
    if unclear or not targets:
        return False
    nr = no_read_roots or []
    hard = _hard_roots(nr, _homes(agy_home))
    for raw in targets:
        if not _desk_top_file(raw, cwd, desk_root, DESK_INSTRUCTION_FILES, must_exist=False):
            return False
        full = raw if os.path.isabs(raw) else os.path.join(str(cwd), raw)
        if any(_is_under(Path(full), r) for r in authorized_repos or []) or not _roots_clear(full, cwd, nr, hard):
            return False
    # a tool's own working-folder argument must be clear of the whole protected floor
    all_paths = _path_args(tool_name, args, include_cwd=True)[0]
    for raw in all_paths:
        if raw in targets:
            continue
        if _is_protected_path(raw, cwd, nr, hard_roots=hard):
            return False
    return True


def _under_notes(raw: str, cwd: Path, desk_root: Path | None) -> bool:
    if desk_root is None:
        return False
    full = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
    return _is_under(full, Path(desk_root) / "notes")


def _linked_folder_below_root(full: str, roots: list[Path]) -> bool:
    """Whether a write target's path passes through a symbolic link in a folder below one of `roots` (the desk, the
    lane repositories): a write there would land wherever that link points. Folders above a root (such as macOS's
    /tmp -> /private/tmp) are not looked at."""
    target = os.path.normpath(full)
    for root in roots:
        for base in dict.fromkeys((os.path.normpath(str(root)), _real(root))):
            if not target.startswith(base.rstrip(os.sep) + os.sep):
                continue
            parts = os.path.relpath(target, base).split(os.sep)[:-1]
            cur = base
            for part in parts:
                cur = os.path.join(cur, part)
                if os.path.islink(cur):
                    return True
    return False


def protected_action(
    tool_name: str,
    args: dict[str, Any],
    *,
    cwd: Path,
    no_read_roots: list[Path] | None = None,
    desk_root: Path | None = None,
    authorized_repos: list[Path] | None = None,
    agy_home: Path | str | None = None,
    allow_desk_settings_read: bool = False,
) -> str:
    """Port of AutoKimi's protectedAction(): return refusal reason or '' if clear.

    Blocks writes/edits to hardlinks (nlink != 1), symlinks resolving into protected files,
    self-modification of agent/hook/reviewer configs, and access to secrets / no_read paths /
    home credential folders (also through a reading shell command's path arguments).
    `allow_desk_settings_read` (the coordinator's read_file / view_file) lets exactly the desk root's own
    regular `settings.json` be read; every other settings file, and any write to it, stays protected.
    """
    nr = no_read_roots or []
    low = (tool_name or "").lower()
    is_write = low in WRITE_EDIT_TOOLS
    paths = _extract_paths_from_args(tool_name, args)
    homes = _homes(agy_home)
    hard = _hard_roots(nr, homes)
    settings_read = allow_desk_settings_read and low in DESK_SETTINGS_READ_TOOLS and desk_root is not None
    desk_settings = frozenset({DESK_SETTINGS_FILE})

    for raw in paths:
        if settings_read and _desk_top_file(raw, cwd, desk_root, desk_settings, must_exist=True):
            full = raw if os.path.isabs(raw) else os.path.join(str(cwd), raw)
            if _roots_clear(full, cwd, nr, hard):
                continue
        why = _is_protected_path(raw, cwd, nr, hard_roots=hard)
        if why:
            return f"cannot access {why}"
        if is_write:
            full = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
            try:
                st = os.lstat(full)
                if os.path.islink(full):
                    real_why = _is_protected_path(os.path.realpath(str(full)), cwd, nr, hard_roots=hard)
                    if real_why:
                        return f"symlink target hits {real_why}"
                    # any symbolic link, wherever it points: a write never follows one automatically
                    return "refusing automatic write through a symbolic link"
                if os.path.isfile(full) and st.st_nlink != 1:
                    return f"refusing automatic write to a hardlinked file (nlink={st.st_nlink})"
            except FileNotFoundError:
                pass
            except OSError:
                return "cannot inspect a write target"
            link_roots = [*(p for p in [desk_root] if p is not None), *(authorized_repos or [])]
            if _linked_folder_below_root(str(full), link_roots):
                return "refusing automatic write through a symbolically linked folder"

    if low in FOLDER_SEARCH_TOOLS:
        # a search of a folder reads (or lists) everything below it, as a recursive shell read does
        looked = _PathScope()
        for raw in _path_args(tool_name, args)[0]:
            for expanded in _expand_home(raw, homes):
                full = expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded)
                if os.path.isdir(full):
                    why = _folder_refusal(full, hard, looked, follow_links=True)
                    if why:
                        return f"cannot search {why}"

    if low in COMMAND_TOOLS:
        allowed = [_real(r) for r in [*(p for p in [desk_root] if p is not None), *(authorized_repos or [])]]
        for command, raw_cwd in _extract_command_items(args):
            ccwd = _command_cwd(raw_cwd, cwd, homes)
            why = _command_refusal(command, ccwd, no_read_roots=nr, homes=homes, hard=hard, allowed=allowed,
                                   desk_root=desk_root)
            if why:
                return why
    elif is_write:
        # Prose written into the desk's notes/ (plans, briefs, logs) may name protected files: only the target
        # path is checked there. Anywhere else the whole payload is inspected.
        if not (paths and all(_under_notes(p, cwd, desk_root) for p in paths)):
            serialized = json.dumps(args, ensure_ascii=False)
            if PROTECTED_ARG_RE.search(serialized):
                return "edit targets protected agent, hook, or reviewer configuration"

    return ""


# ---------------------------------------------------------------------------------------------- lane write guard

# Programs that create, change, move or remove files (or fetch into them) wherever they are pointed.
_LANE_MUTATING_PROGRAMS = frozenset({
    "cp", "mv", "rm", "rmdir", "touch", "mkdir", "ln", "chmod", "chown", "chgrp", "truncate", "install", "rsync",
    "tee", "patch", "unlink", "shred", "dd", "ditto", "curl", "wget", "mkfifo", "mknod", "setfacl", "xattr",
})
_INTERPRETER_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|pypy\d*|node|nodejs|deno|bun|ruby|perl|php|"
                             r"sh|bash|zsh|dash|ksh|fish|osascript|tclsh|lua)$")
_INLINE_CODE_OPTIONS = frozenset({"-c", "-e", "-E", "-r", "-p", "--eval", "--print", "--command", "eval"})
# Wrappers that run the program after them; the value-taking options of each are skipped with their value.
_WRAPPERS = {
    "env": ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"), "command": (), "exec": (), "nohup": (),
    "nice": ("-n", "--adjustment"), "time": (), "timeout": ("-s", "--signal", "-k", "--kill-after"),
    "xargs": ("-I", "-n", "-P", "-L", "-s", "-d", "-E", "-a", "--arg-file", "--max-args", "--max-procs"),
    "stdbuf": ("-i", "-o", "-e"), "caffeinate": ("-t", "-w"), "doas": ("-u",), "sudo": ("-u", "-g", "-C"),
}
_GIT_READ_SUBCOMMANDS = frozenset({
    "status", "log", "show", "diff", "grep", "blame", "annotate", "ls-files", "ls-tree", "rev-parse", "rev-list",
    "describe", "shortlog", "cat-file", "for-each-ref", "show-ref", "name-rev", "merge-base", "whatchanged",
    "cherry", "count-objects", "help", "version", "check-ignore", "check-attr", "ls-remote", "show-branch",
    "diff-tree", "diff-files", "diff-index", "var", "range-diff",
})
_GIT_VALUE_GLOBALS = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env")
# Options that make `git branch` / `git tag` change refs (a listing form with one of them is a write). For a branch,
# -a/--all, -r/--remotes, -v/--verbose only list; for a tag, -a/--annotate, -s/--sign and -u create one.
_GIT_BRANCH_WRITE_LONG = frozenset({
    "--delete", "--move", "--copy", "--force", "--set-upstream-to", "--unset-upstream", "--edit-description",
    "--track", "--no-track", "--create-reflog", "--recurse-submodules",
})
_GIT_BRANCH_WRITE_SHORT = "dDmMcCfut"
_GIT_TAG_WRITE_LONG = frozenset({
    "--delete", "--force", "--annotate", "--sign", "--local-user", "--message", "--file", "--edit", "--create-reflog",
    "--trailer",
})
_GIT_TAG_WRITE_SHORT = "dfasumFe"


# Listing options of `git branch` / `git tag` whose value may be a separate word (`--sort -committerdate`): that
# word is the option's value, never a write flag or a ref name. --color, --column and --abbrev take a value only
# as `--color=WHEN` (git's optional arguments), so a separate word after them is read on its own, as git reads it.
_GIT_LIST_VALUE_OPTIONS = (
    "--sort", "--format", "--points-at", "--contains", "--no-contains", "--merged", "--no-merged",
)
_GIT_LIST_FILTER_OPTIONS = ("--points-at", "--contains", "--no-contains", "--merged", "--no-merged")
_GIT_LIST_OPTARG_OPTIONS = ("--color", "--column", "--abbrev")
_GIT_LIST_FLAGS = (
    "--list", "--all", "--remotes", "--verbose", "--no-color", "--no-column", "--no-abbrev", "--show-current",
    "--ignore-case", "--omit-empty",
)


def _git_ref_writes(sub: str, rest: list[str]) -> bool:
    """Whether `git branch|tag REST` creates, changes or removes a ref (a plain listing does not)."""
    long_w, short_w = ((_GIT_BRANCH_WRITE_LONG, _GIT_BRANCH_WRITE_SHORT) if sub == "branch"
                       else (_GIT_TAG_WRITE_LONG, _GIT_TAG_WRITE_SHORT))
    # Only these make the command a listing; `--sort`/`--format` merely shape one and,
    # with a ref name and no `--list`, still create that ref.
    listing_names = ("--list", "--show-current", *_GIT_LIST_FILTER_OPTIONS)
    listing_known = (*_GIT_LIST_VALUE_OPTIONS, *_GIT_LIST_OPTARG_OPTIONS, *_GIT_LIST_FLAGS)
    positional: list[str] = []
    listing = False
    i = 0
    while i < len(rest):
        w = rest[i]
        i += 1
        if w == "--":
            positional.extend(rest[i:])
            break
        name, eq, _ = w.partition("=")
        if w.startswith("--"):
            if name in long_w or (len(name) > 3 and any(o.startswith(name) for o in long_w)
                                   and not any(o.startswith(name) for o in listing_known)):
                return True
            full = next((o for o in _GIT_LIST_VALUE_OPTIONS
                         if o == name or (len(name) > 3 and o.startswith(name))), "")
            if full:
                listing = listing or full in _GIT_LIST_FILTER_OPTIONS
                if not eq and i < len(rest):
                    i += 1  # the option's value, given as the next word (`--sort -committerdate`)
            elif any(o == name or (len(name) > 3 and o.startswith(name)) for o in listing_names):
                listing = True
        elif w.startswith("-") and len(w) > 1:
            if set(w[1:]) & set(short_w):
                return True
            if "l" in w[1:]:
                listing = True
        else:
            positional.append(w)
    return not (listing or not positional)


def _git_writes(args: list[str]) -> tuple[bool, list[str]]:
    """(whether a `git ARGS` call may change a repository or its files, the folders it names with -C / --git-dir /
    --work-tree). A subcommand that is not known to only read counts as a write (fail closed)."""
    dirs: list[str] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        w = args[i]
        name, eq, val = w.partition("=")
        i += 1
        if name in _GIT_VALUE_GLOBALS:
            if not eq:
                val = args[i] if i < len(args) else ""
                i += 1
            if name in ("-C", "--git-dir", "--work-tree") and val:
                dirs.append(val)
    if i >= len(args):
        return False, dirs
    sub, rest = args[i], args[i + 1:]
    if sub in _GIT_READ_SUBCOMMANDS:
        return False, dirs
    first = rest[0] if rest else ""
    positional = [w for w in rest if not w.startswith("-")]
    if sub in ("branch", "tag"):
        return _git_ref_writes(sub, rest), dirs
    if sub == "remote":
        return not (not positional and all(w in ("-v", "--verbose") for w in rest)
                    or first in ("show", "get-url")), dirs
    if sub == "stash":
        return first not in ("list", "show"), dirs
    if sub == "worktree":
        return first != "list", dirs
    if sub in ("notes", "submodule"):
        return first not in ("list", "show", "status"), dirs
    if sub == "config":
        reads = any(w.startswith(("--get", "--list")) or w == "-l" for w in rest)
        changes = any(w.partition("=")[0] in ("--unset", "--unset-all", "--add", "--replace-all", "--rename-section",
                                              "--remove-section", "--edit", "-e") for w in rest)
        return not reads or changes, dirs
    return True, dirs


# Wrapper options that set the working folder of the program they run (`env -C DIR`, `env --chdir=DIR`, `sudo -D`).
_WRAPPER_CHDIR = {"env": ("-C", "--chdir"), "sudo": ("-D", "--chdir")}


def _program_and_args(seg: list[str]) -> tuple[str, list[str], list[str]]:
    """The program a command segment runs (its basename), its arguments, and the working folders wrappers move it to
    (in order, each relative to the one before), past `NAME=VALUE` assignments and wrappers such as env, nice,
    timeout, xargs and nohup. `env -S STRING` runs the words of STRING, so they are read as the rest of the segment."""
    chdirs: list[str] = []
    seg = list(seg)
    i = 0
    while i < len(seg):
        w = seg[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            i += 1
            continue
        prog = os.path.basename(w)
        if prog in _WRAPPERS:
            takes = _WRAPPERS[prog]
            chdir_opts = _WRAPPER_CHDIR.get(prog, ())
            i += 1
            while i < len(seg) and (seg[i].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", seg[i])):
                word = seg[i]
                i += 1
                if word == "--":
                    break
                if not word.startswith("-"):
                    continue  # env's NAME=VALUE
                name, eq, val = word.partition("=")
                if word.startswith("--"):
                    # a long option, or (getopt) a start of one of 4+ characters
                    full = next((o for o in (*takes, *chdir_opts) if o.startswith("--")
                                 and (o == name or (len(name) > 3 and o.startswith(name)))), "")
                    if not full:
                        continue
                    if not eq:
                        val = seg[i] if i < len(seg) else ""
                        i += 1
                else:
                    # a cluster of short options (getopt): flags such as env's -i / -0 / -v, until the first letter
                    # that takes a value, which takes the rest of the word or the next word (`env -iC DIR`, `-iCDIR`)
                    full, val = "", ""
                    for k, ch in enumerate(word[1:], start=1):
                        if f"-{ch}" in takes or f"-{ch}" in chdir_opts:
                            full, val = f"-{ch}", word[k + 1:]
                            break
                    if not full:
                        continue
                    if not val:
                        val = seg[i] if i < len(seg) else ""
                        i += 1
                if full in chdir_opts:
                    chdirs.append(val)
                elif prog == "env" and full in ("-S", "--split-string"):
                    seg[i:i] = _shell_words(val) or val.split()  # the words env runs
            if prog == "timeout" and i < len(seg):
                i += 1  # the duration
            continue
        return prog, seg[i + 1:], chdirs
    return "", [], chdirs


def _segment_mutates(prog: str, args: list[str]) -> tuple[bool, list[str]]:
    """(whether one command segment changes files, extra folders it acts in)."""
    if not prog or prog == "hansa":
        return False, []
    if prog in _LANE_MUTATING_PROGRAMS:
        return True, []
    shorts = [w[1:] for w in args if w.startswith("-") and not w.startswith("--")]
    if prog in ("sed", "gsed"):
        return any("i" in s for s in shorts) or any(w.startswith("--in-place") for w in args), []
    if prog == "perl" and any("i" in s for s in shorts):
        return True, []
    if prog in ("awk", "gawk") and "inplace" in args:
        return True, []
    if prog in ("sort", "gsort"):
        return any(w.startswith("--output") or (w.startswith("-o")) for w in args), []
    if prog == "find":
        return bool(helper_bash.FIND_ACTIONS & set(args)), []
    if prog == "git":
        return _git_writes(args)
    if _INTERPRETER_RE.match(prog):
        return bool(_INLINE_CODE_OPTIONS & set(args)) or any(
            w.startswith("-") and not w.startswith("--") and w[1:2] in "ce" and len(w) > 2 for w in args), []
    return False, []


_BODY_WORD_BREAK = frozenset(" \t\r\n;&|()<>")


def _expansion_pairs(command: str, i: int) -> tuple[int, bool]:
    """(the index just past the end of the `${...}` expansion or backtick pair that starts at `i`, whether it ends
    and every parenthesis in it pairs up). Quotes and backslash escapes are skipped over inside `${...}`, whose
    braces nest; a backtick pair ends at the next backtick that is not escaped. One that never ends runs to the
    text's end."""
    n = len(command)
    depth, parens = 0, 0
    braces = command[i] == "$"
    j = i + 2 if braces else i + 1
    while j < n:
        c = command[j]
        if c == "\\":
            j += 2
            continue
        if not braces and c == "`":
            return j + 1, parens == 0
        if braces and c == "'":
            k = command.find("'", j + 1)
            if k < 0:
                return n, False
            j = k + 1
            continue
        if braces and c == '"':
            j += 1
            while j < n and command[j] != '"':
                j += 2 if command[j] == "\\" else 1
            if j >= n:
                return n, False
            j += 1
            continue
        if braces and c == "{":
            depth += 1
        elif braces and c == "}":
            if not depth:
                return j + 1, parens == 0
            depth -= 1
        elif c == "(":
            parens += 1
        elif c == ")":
            parens -= 1
            if parens < 0:
                return j + 1, False
        j += 1
    return n, False


def _command_substitution_end(command: str, i: int, unsure: list[str] | None = None) -> int:
    """Index just past the `)` closing a `$(` whose body starts at `i`, or -1 when it is never closed. Nested
    parentheses and `$(...)`, single quotes, double quotes (with their own `$(...)`) and backslash escapes are
    skipped over, so a `)` inside them does not close it.

    A loop with a stack of its own, never a recursion, so any depth of nesting is scanned without reaching
    Python's recursion limit: each entry is the count of open plain parentheses of one `$(` body, or None for
    a double-quoted stretch inside one. Each character is looked at a bounded number of times, so the cost grows
    with the text's length only.

    Some of what a body may hold is not followed here, and a `)` in it would close the body too early: a
    here-document (`<<`), a comment (a `#` that starts a word), the patterns of a `case` statement, and a `${...}`
    expansion or backtick pair whose parentheses do not pair up (`${x%)}`). With `unsure` given, the first of
    them met in a body, at any depth, is noted there; the caller then counts the text as one it cannot read for
    sure (fail closed). Inside a `${...}` or backtick pair whose parentheses pair up nothing more is looked for.
    The index returned is the same either way."""
    n = len(command)
    stack: list[int | None] = [0]
    looked_to = i  # where the last look into a `${...}` or backtick pair ended: nothing inside it is looked at again
    while i < n:
        c = command[i]
        if c == "\\":
            i += 2
            continue
        if stack[-1] is None:  # inside double quotes
            if c == '"':
                stack.pop()
                i += 1
            elif command.startswith("$(", i):
                stack.append(0)
                i += 2
            else:
                i += 1
            continue
        if unsure is not None and not unsure and i >= looked_to:
            starts_word = command[i - 1] in _BODY_WORD_BREAK if i else True
            if c == "#" and starts_word:
                unsure.append("a comment")
            elif c == "<" and command.startswith("<<", i) and not command.startswith("<<<", i) and (
                    not i or command[i - 1] != "<"):
                unsure.append("a here-document")
            elif c == "c" and starts_word and command.startswith("case", i) and command[i + 4:i + 5] in (
                    " ", "\t", "\r", "\n"):
                unsure.append("a case statement")
            elif c == "`" or command.startswith("${", i):
                looked_to, paired = _expansion_pairs(command, i)
                if not paired:
                    unsure.append("an expansion whose parentheses do not pair up")
        if c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                return -1
            i = j + 1
            continue
        if c == '"':
            stack.append(None)
        elif command.startswith("$(", i):
            stack.append(0)
            i += 2
            continue
        elif c == "(":
            stack[-1] += 1
        elif c == ")":
            if stack[-1]:
                stack[-1] -= 1
            else:
                stack.pop()
                if not stack:
                    return i + 1
        i += 1
    return -1


_DESCRIPTOR_RE = re.compile(r"\d+|\{[A-Za-z_][A-Za-z0-9_]*\}")  # `2>x`; `{fd}>x` opens a descriptor named fd


def _shell_tokens(
    command: str, subs: list[tuple[int, str]] | None = None, unsure: list[str] | None = None,
) -> list[tuple[str, bool]] | None:
    """(word, is_operator) tokens of a shell command, quote-aware: a run of UNQUOTED, unescaped `();<>|&` is one
    operator token and an unquoted line break is a `;`; the same characters quoted or escaped are part of a word
    (so `grep '>' app.txt` has no redirection). A descriptor number or a named descriptor right before a
    redirection (`2>`, `{fd}>`) is dropped.
    Single quotes keep everything; in double quotes a backslash escapes `\\ " $` and a backtick. A command
    substitution `$(...)`, unquoted or in double quotes, stays part of its word as written, and its body is added
    to `subs` with the index of that word. None when a quote or a `$(` is left open (the caller then reads the
    command loosely, fail closed). `#` starts no comment (stricter). With `unsure` given, a note is added to it
    when a substitution's body holds what may end it too early (`_command_substitution_end`): the caller then
    reads the command loosely as well."""
    out: list[tuple[str, bool]] = []
    word: list[str] = []
    has_word = False
    i, n = 0, len(command)

    def end_word() -> None:
        nonlocal word, has_word
        if has_word:
            out.append(("".join(word), False))
        word, has_word = [], False

    while i < n:
        c = command[i]
        if c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                return None
            word.append(command[i + 1:j])
            has_word = True
            i = j + 1
            continue
        if c == '"':
            i += 1
            while i < n and command[i] != '"':
                if command[i] == "\\" and i + 1 < n and command[i + 1] in '\\"$`\n':
                    if command[i + 1] != "\n":
                        word.append(command[i + 1])
                    i += 2
                    continue
                if command.startswith("$(", i):
                    j = _command_substitution_end(command, i + 2, unsure)
                    if j < 0:
                        return None
                    if subs is not None:
                        subs.append((len(out), command[i + 2:j - 1]))
                    word.append(command[i:j])
                    i = j
                    continue
                word.append(command[i])
                i += 1
            if i >= n:
                return None
            has_word = True
            i += 1
            continue
        if c == "\\":
            if i + 1 < n and command[i + 1] != "\n":
                word.append(command[i + 1])
                has_word = True
            i += 2
            continue
        if c in "\r\n":
            end_word()
            out.append((";", True))
            i += 1
            continue
        if c in " \t":
            end_word()
            i += 1
            continue
        if command.startswith("$(", i):
            j = _command_substitution_end(command, i + 2, unsure)
            if j < 0:
                return None
            if subs is not None:
                subs.append((len(out), command[i + 2:j - 1]))
            word.append(command[i:j])
            has_word = True
            i = j
            continue
        if c in "();<>|&":
            j = i
            while j < n and command[j] in "();<>|&":
                j += 1
            if has_word and _DESCRIPTOR_RE.fullmatch("".join(word)) and command[i] in "<>":
                word, has_word = [], False  # `2>file`, `{fd}>file`: the descriptor, not a word
            end_word()
            out.append((command[i:j], True))
            i = j
            continue
        word.append(c)
        has_word = True
        i += 1
    end_word()
    return out


def _lane_shell_write(
    command: str, cwd: Path, *, lane_trees: list[Path], homes: list[Path], depth: int = 0,
) -> bool:
    """Whether a shell command changes files inside a lane repository or the desk's lane worktrees: a redirection
    (`>`, `>>`, `&>`, ...) into one, or a file-changing program (cp, mv, rm, touch, mkdir, tee, in-place sed or
    perl, patch, chmod, a git write subcommand, an interpreter's inline code, ...) run in one or naming a path in
    one. `cd DIR` inside the command moves the working folder for what follows, and a wrapper's `env -C DIR` /
    `--chdir` moves the program's own. Only unquoted operator characters redirect or separate (`_shell_tokens`).
    A command substitution `$(...)` is one word of its command, and its own body is checked the same way.
    Reading commands never count. A command with an unclosed quote is read loosely (fail closed), one whose
    substitution may end too early (`_command_substitution_end`) loosely as well as split, and one whose
    substitutions nest deeper than `_COMMAND_NESTING` counts as a write (Tier 0 refuses such a command before it
    comes here: `NESTING_REASON`)."""
    if depth > _COMMAND_NESTING:
        return True
    roots: list[str] = []
    for r in lane_trees:
        for spelling in (os.path.normpath(str(r)), _real(r)):
            if spelling not in roots:
                roots.append(spelling)

    def in_lane(path: str) -> bool:
        real = _real(path)
        norm = os.path.normpath(path)
        return any(_real_under(real, r) or _real_under(norm, r) for r in roots)

    def names_lane(word: str, at: Path) -> bool:
        for cand in _word_path_candidates(word):
            for expanded in _expand_home(cand, homes):
                full = expanded if os.path.isabs(expanded) else os.path.join(str(at), expanded)
                if in_lane(full):
                    return True
        return False

    def mentions_lane(text: str) -> bool:
        return any(r.rstrip(os.sep) in text for r in roots)

    def strict(words: list[tuple[str, bool]], subs: list[tuple[int, str]]) -> bool:
        at = cwd
        bodies: dict[int, list[str]] = {}
        for index, body in subs:
            bodies.setdefault(index, []).append(body)
        seg: list[str] = []
        redirect_next = False
        dup = False

        def finish(seg: list[str], at: Path) -> tuple[bool, Path]:
            if not seg:
                return False, at
            prog, args, chdirs = _program_and_args(seg)
            if prog in ("cd", "pushd"):
                target = next((a for a in args if not a.startswith("-")), "")
                if not target:
                    return False, homes[0] if homes else at
                expanded = _expand_home(target, homes)[0]
                return False, Path(os.path.normpath(expanded if os.path.isabs(expanded)
                                                    else os.path.join(str(at), expanded)))
            mutates, dirs = _segment_mutates(prog, args)
            if not mutates:
                return False, at
            # the program's own working folder: a wrapper such as `env -C DIR` moves it (each relative to the last)
            run_at = at
            for d in chdirs:
                expanded = _expand_home(d, homes)[0] if d else str(run_at)
                run_at = Path(os.path.normpath(expanded if os.path.isabs(expanded)
                                               else os.path.join(str(run_at), expanded)))
            if in_lane(str(run_at)) or any(names_lane(d, run_at) for d in dirs):
                return True, at
            if any(names_lane(w, run_at) for w in args) or mentions_lane(" ".join([*chdirs, *args])):
                return True, at
            return False, at

        for index, (w, is_op) in enumerate(words):
            # a command substitution in this word runs first, in the shell's working folder at this point
            if any(_lane_shell_write(body, at, lane_trees=lane_trees, homes=homes, depth=depth + 1)
                   for body in bodies.get(index, ())):
                return True
            if redirect_next:
                redirect_next = False
                if dup and (w.isdigit() or w == "-"):
                    continue  # `2>&1`, `>&-`: a descriptor, not a file
                if not is_op and names_lane(w, at):
                    return True
            if is_op:
                if ">" in w:
                    redirect_next, dup = True, w.endswith("&") or w.startswith(">&")
                    continue
                if "<" in w:
                    continue
                hit, at = finish(seg, at)
                if hit:
                    return True
                seg = []
                continue
            seg.append(w)
        hit, _ = finish(seg, at)
        return hit

    def loose(line: str) -> bool:
        words = _fallback_words(line)
        mutating = ">" in line or any(
            os.path.basename(w) in _LANE_MUTATING_PROGRAMS or os.path.basename(w) in ("git", "sed", "perl", "sort",
                                                                                         "find", "awk")
            or _INTERPRETER_RE.match(os.path.basename(w)) for w in words)
        if not mutating:
            return False
        return in_lane(str(cwd)) or mentions_lane(line) or any(names_lane(w, cwd) for w in words)

    subs: list[tuple[int, str]] = []
    unsure: list[str] = []
    tokens = _shell_tokens(command, subs, unsure)
    if tokens is None:
        return loose(command)
    if unsure and loose(command):
        return True  # a substitution that may end too early: read loosely as well as split (fail closed)
    return strict(tokens, subs)


# ---------------------------------------------------------------------------------------------- hansa commands


def _hansa_allowed(rest: list[str]) -> bool:
    """Whether `hansa <rest>` matches the coordinator's allow-list in hansa/up.py (Claude Code's grammar)."""
    if not rest:
        return False
    if rest[0] in HANSA_ALLOWED_WHOLE:
        return True
    if tuple(rest) in HANSA_ALLOWED_EXACT:
        return True
    return len(rest) >= 2 and tuple(rest[:2]) in HANSA_ALLOWED_SUB


def _option_values(after: list[str], full: str, min_len: int) -> list[str] | None:
    """Values given to long option `full` (or a start of it at least min_len long) before `--`; None if absent."""
    found: list[str] | None = None
    i = 0
    while i < len(after):
        w = after[i]
        i += 1
        if w == "--":
            break
        if not w.startswith("--"):
            continue
        name, eq, val = w.partition("=")
        if len(name) >= min_len and full.startswith(name):
            if not eq:
                val = after[i] if i < len(after) else ""
                i += 1
            found = (found or []) + [val]
    return found


# `hansa release`'s own options (hansa/cli.py): --show ID, --stop ID and --direct WHY take a value, --fixed takes one
# optionally, -h/--help none. argparse takes a long option by any start of its name, so `--st` is `--stop` (and the
# ambiguous `--s` is counted as `--stop` too: refusing it changes nothing, as hansa would refuse it as well).
_RELEASE_VALUE_OPTIONS = ("--show", "--stop", "--direct", "--fixed")


def _release_stop_option(word: str) -> bool:
    """Whether one word is `hansa release --stop` (any start of it at least three characters long, `=VALUE` too)."""
    name = word.partition("=")[0]
    return name.startswith("--") and len(name) >= 3 and "--stop".startswith(name)


def _is_release_option(word: str) -> bool:
    """Whether argparse (CPython's _parse_optional) reads one word of `hansa release` as an option, not a value or a
    positional word. `hansa release` has no option that looks like a negative number, so `-1` and `-.5` are words;
    so are `-` and a word with a space and no `=` (`"-foo bar"`); `--` is the separator, handled by the caller."""
    if not word.startswith("-") or len(word) < 2 or word == "--":
        return False
    if "=" in word:
        return True
    return not (re.fullmatch(r"-\d+|-\d*\.\d+", word) or " " in word)


def _release_answer_or_stop(after: list[str]) -> bool:
    """Whether `hansa release <after>` answers a release (`yes`/`no` as its lane) or stops one (`--stop`).

    Follows argparse as hansa/cli.py sets it up, and leans to refusing where a reading is unclear: every option word
    before `--` counts (`--stop` as a note word after `--` does not), the first positional word, after the values the
    options take, is the lane, compared with hansa.desk.answer_name (any case, surrounding whitespace). A word an
    option takes as its value (`--direct no`, `--fixed none`) is that value, as for hansa/cli.py, never the lane."""
    options = after[:after.index("--")] if "--" in after else after
    if any(_release_stop_option(w) for w in options):
        return True
    i = 0
    while i < len(after):
        w = after[i]
        i += 1
        if w == "--":  # everything after it is positional: the first word is the lane
            return i < len(after) and answer_name(after[i])
        if _is_release_option(w):
            name, eq, _ = w.partition("=")
            takes_value = name.startswith("--") and len(name) >= 3 and any(
                o.startswith(name) for o in _RELEASE_VALUE_OPTIONS)
            # argparse gives the option the next word unless that word is `--` or itself an option (`--direct -`,
            # `--direct -1`, `--direct "-foo bar"` all take their value)
            if takes_value and not eq and i < len(after) and after[i] != "--" and not _is_release_option(after[i]):
                i += 1  # the option's value, not the lane
            continue
        return answer_name(w)  # the first positional word is the lane; the rest is the note
    return False


def _untrusted_release_refusal_in(words: list[str]) -> bool:
    """Whether the words after a `release` in a hansa command not read plainly (another desk, options before the
    command) name an answer (`yes`/`no`) or a `--stop` anywhere: such a command is refused, not reviewed."""
    if "release" not in words:
        return False
    after = words[words.index("release") + 1:]
    return any(answer_name(w) or _release_stop_option(w) for w in after)


def _untrusted_review_reason(rest: list[str]) -> str:
    """Why an allow-listed hansa command still needs review on an untrusted [hansa] turn; '' if it does not."""
    sub, after = rest[0], rest[1:]
    if sub == "resume":
        return "`hansa resume` restarts work, so on an untrusted [hansa] turn it needs review"
    if sub == "concurrency" and after:
        return "`hansa concurrency N` changes how many tasks run, so on an untrusted [hansa] turn it needs review"
    if sub == "lane" and after[:1] in (["set"], ["try"]):
        return f"`hansa lane {after[0]}` changes a lane, so on an untrusted [hansa] turn it needs review"
    if sub == "ask" and _option_values(after, "--close", len("--close")) is not None:
        return "`hansa ask --close` closes a Principal to-do, so on an untrusted [hansa] turn it needs review"
    if sub == "decide":
        by = _option_values(after, "--by", 3)
        if by is not None and any(v.strip() not in ("coordinator", "assumption") for v in by):
            return "`hansa decide --by principal` records a Principal decision, so on an untrusted [hansa] turn it needs review"
    return ""


# Fixed: an unrecognized subcommand (or any other supplied word) is never echoed.
HANSA_NOT_ALLOWED_REASON = "This hansa command is not on the coordinator allow-list; it needs review."

DESK_MISMATCH_REASON = (
    "`hansa --desk` names a desk other than this one (or cannot be resolved); a command on another desk needs review."
)


def _desk_option(word: str) -> tuple[bool, str | None]:
    """(is a --desk option, its value when given with `=`) for one word; argparse takes --d/--de/--des too."""
    name, eq, val = word.partition("=")
    if len(name) >= 3 and "--desk".startswith(name):
        return True, (val if eq else None)
    return False, None


def _pin_desk(rest: list[str], *, cwd: Path | None, desk_root: Path | None) -> tuple[list[str], bool]:
    """(the words without leading `--desk DIR` options, every --desk named this desk).

    hansa takes --desk only before its command (hansa/cli.py); one given there must resolve (against the command's
    working folder, realpath) to the current desk root. A --desk anywhere after the command, a missing or empty
    value, or no known desk root counts as a mismatch."""
    out: list[str] = []
    ok = True
    i = 0
    in_globals = True
    while i < len(rest):
        w = rest[i]
        i += 1
        if w == "--":
            out.extend(rest[i - 1:])
            break
        is_desk, val = _desk_option(w) if w.startswith("--") else (False, None)
        if not is_desk:
            if not w.startswith("-"):
                in_globals = False
            out.append(w)
            continue
        if not in_globals:
            ok = False
            out.append(w)
            continue
        if val is None:
            val = rest[i] if i < len(rest) else ""
            i += 1
        if desk_root is None or not val or "\x00" in val or val.startswith("~"):
            ok = False
            continue
        if not os.path.isabs(val) and cwd is None:
            ok = False
            continue
        full = val if os.path.isabs(val) else os.path.join(str(cwd), val)
        if _real(full) != _real(desk_root):
            ok = False
    return out, ok


def desk_pin_refusal(command: str, *, cwd: Path | None, desk_root: Path | None) -> bool:
    """Whether a plain hansa command names a --desk that is not the current desk (or names one malformed)."""
    rest = _hansa_rest(command)
    if rest is None or not any(w.startswith("--") and _desk_option(w)[0] for w in rest):
        return False
    return not _pin_desk(rest, cwd=cwd, desk_root=desk_root)[1]


def classify_hansa_command(
    command: str,
    *,
    untrusted: bool,
    cwd: Path | None = None,
    desk_root: Path | None = None,
    role: str = "coordinator",
) -> Tier0Verdict | None:
    """Tier-0 verdict for one plain `hansa ...` command line; None when it is not one.

    `hansa coordinator` and `hansa up` (up.SESSION_STARTS) and hansa's hidden commands (cli.HIDDEN_COMMANDS), with
    any options, are denied on every turn for every role, as the hard floor denies them (`_session_start_refusal`).
    Principal turns: exactly hansa/up.py's allow-list is auto-approved; any other form goes to review.
    Untrusted [hansa] turns, coordinator: the same list, as Claude Code's coordinator has it (asking for, listing and
    showing releases included), but answering a release (`hansa release yes|no ...`) or stopping one (`--stop`) is
    denied, and the state-changing forms (resume, concurrency N, lane set/try, ask --close, decide --by principal) go
    to review. Untrusted turns, any other role (the operator helper): every `hansa release` is denied, as only the
    coordinator asks for releases.
    A `--desk DIR` (or `--desk=DIR`) must name the current desk (`desk_root`, resolved with realpath against `cwd`);
    any other desk, a malformed value or no known desk root goes to review; on an untrusted turn a `yes`, `no` or
    `--stop` after its `release` is still denied (so are options before the command)."""
    rest = _hansa_rest(command)
    if rest is None:
        return None
    refused = _hansa_word_refusal(rest)  # the hard floor's (`_command_refusal`), on any desk, turn or role
    if refused:
        return Tier0Verdict("deny", refused)
    helper = (role or "").strip().lower() != "coordinator"

    def unread_release(words: list[str]) -> Tier0Verdict | None:
        """The deny for a release in a form not read plainly (another desk, options before the command)."""
        if not untrusted:
            return None
        if helper and "release" in words:
            return Tier0Verdict("deny", UNTRUSTED_HELPER_RELEASE_REASON)
        if _untrusted_release_refusal_in(words):
            return Tier0Verdict("deny", UNTRUSTED_RELEASE_REASON)
        return None

    if any(w.startswith("--") and _desk_option(w)[0] for w in rest):
        pinned, desk_ok = _pin_desk(rest, cwd=cwd, desk_root=desk_root)
        if not desk_ok:
            return unread_release(rest) or Tier0Verdict("review", DESK_MISMATCH_REASON)
        rest = pinned
    if not rest or rest[0].startswith("-"):
        return unread_release(rest) or Tier0Verdict(
            "review", "hansa's options go after its command; this form needs review.")
    if untrusted:
        if rest[0] == "release" and helper:
            return Tier0Verdict("deny", UNTRUSTED_HELPER_RELEASE_REASON)
        if rest[0] == "release" and _release_answer_or_stop(rest[1:]):
            return Tier0Verdict("deny", UNTRUSTED_RELEASE_REASON)
        why = _untrusted_review_reason(rest)
        if why:
            return Tier0Verdict("review", why + ".")
    if _hansa_allowed(rest):
        return Tier0Verdict("auto_approve", "Safe Hansa coordination command (hansa/up.py allow-list).")
    return Tier0Verdict("review", HANSA_NOT_ALLOWED_REASON)


_HANSA_RELEASE_RE = re.compile(r"\bhansa\b[\s\S]*\brelease\b")
# What a shell may put nothing for inside a word: a variable, a command substitution, a backtick pair.
_SHELL_EXPANSION_RE = re.compile(
    r"\$\{[^}]*\}|\$\([^()]*\)|\$[A-Za-z_][A-Za-z0-9_]*|\$[@*#?$!0-9-]|`[^`]*`")


def _shell_readings(command: str) -> tuple[list[str], bool]:
    """(a command's text as written and as a shell reads it, whether text nested deeper than `_COMMAND_NESTING`
    levels was left unread). The readings: its words with quotes and backslashes removed (`h''ansa`, `"hansa"`,
    `rel\\ease` and `$'hansa'` are all the plain word), joined by spaces with its operators kept; the same with
    each expansion that may come out empty dropped from inside a word (`h${x}ansa`); and the readings of every
    command substitution's body and of every quoted word that holds spaces (`sh -c '...'`), level by level
    (`_command_texts`). A text the shell cannot split is read by its loosely split words (fail closed)."""
    texts, unread = _command_texts(command)
    out: list[str] = []
    for text, tokens in texts:
        words = _fallback_words(text) if tokens is None else [w for w, _ in tokens]
        out.extend((text, " ".join(words), " ".join(_SHELL_EXPANSION_RE.sub("", w) for w in words)))
    return list(dict.fromkeys(out)), unread


def _untrusted_release_reason(
    command: str, *, cwd: Path | None = None, desk_root: Path | None = None, role: str = "coordinator",
) -> str:
    """The reason a command on an untrusted turn is refused as a hansa release; '' when it is not refused so.

    One plain hansa command is judged by classify_hansa_command with the command's own working folder and the desk
    root (so `--desk <this desk>` reads as plainly as no --desk): the coordinator's plain request, list or --show
    passes, an answer or a --stop does not; a helper's `hansa release` never passes."""
    verdict = classify_hansa_command(command, untrusted=True, cwd=cwd, desk_root=desk_root, role=role)
    if verdict is not None:
        if verdict.decision == "deny" and verdict.reason in _UNTRUSTED_RELEASE_REASONS:
            return verdict.reason
        return ""
    # Anything but one plain hansa command (chained, wrapped, expanded): any `hansa ... release` in the whole text is
    # refused (fail-closed), as an answer or a --stop could hide in it. The text is read as written and as the
    # shell reads it, so the two words split by quotes or backslashes are the same two words. A command nested
    # deeper than it is read could hide one too (Tier 0 refuses such a command before this: NESTING_REASON).
    readings, unread = _shell_readings(command)
    if unread or any(_HANSA_RELEASE_RE.search(text) for text in readings):
        return UNTRUSTED_RELEASE_REASON
    return ""


def _untrusted_release(
    command: str, *, cwd: Path | None = None, desk_root: Path | None = None, role: str = "coordinator",
) -> bool:
    """Whether a command on an untrusted turn is refused as a hansa release (see _untrusted_release_reason)."""
    return bool(_untrusted_release_reason(command, cwd=cwd, desk_root=desk_root, role=role))


def _safe_hansa_command(command: str, *, allow_mutating: bool) -> bool:
    """Kept for callers of the old helper: True iff Tier 0 auto-approves this hansa command."""
    v = classify_hansa_command(command, untrusted=not allow_mutating)
    return v is not None and v.decision == "auto_approve"


# ---------------------------------------------------------------------------------------------- carve-out


def _agy_file_path_ok(
    raw: str,
    *,
    cwd: Path,
    agy_home: Path | str,
    directory: tuple[str, ...],
    matches: Callable[[tuple[str, ...]], bool],
) -> bool:
    """Require an exact path to a single-link regular file with no symlinks from .gemini down."""
    if not raw or "\x00" in raw or raw.startswith("~"):
        return False
    if any(seg == ".." for seg in re.split(r"[/\\]+", raw)):
        return False
    home = os.path.normpath(str(agy_home))
    if not os.path.isabs(home):
        return False
    base = (".gemini", "antigravity-cli", *directory)
    full = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(str(cwd), raw))
    segs = tuple(os.path.relpath(full, os.path.join(home, *base)).split(os.sep))
    if not matches(segs):
        return False
    tail = (*base, *segs)
    cur = home
    for seg in tail:
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            return False
    expected = os.path.join(_real(home), *tail)
    if _real(full) != expected:
        return False
    try:
        st = os.lstat(full)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def active_output_path_ok(
    raw: str, *, cwd: Path, agy_home: Path | str, active_conversation_id: str,
) -> bool:
    """Only the active conversation's own steps/<step>/output.txt qualifies."""
    cid = active_conversation_id or ""
    if not _SAFE_SEGMENT_RE.match(cid):
        return False
    return _agy_file_path_ok(
        raw, cwd=cwd, agy_home=agy_home, directory=("brain", cid, ".system_generated", "steps"),
        matches=lambda s: len(s) == 2 and s[1] == "output.txt" and bool(_SAFE_SEGMENT_RE.match(s[0])),
    )


def hansa_mcp_schema_path_ok(raw: str, *, cwd: Path, agy_home: Path | str) -> bool:
    """Only the exact schema and instruction files for Hansa's lazy MCP servers qualify."""
    return _agy_file_path_ok(
        raw, cwd=cwd, agy_home=agy_home, directory=("mcp",), matches=lambda tail: tail in _HANSA_MCP_SCHEMA_FILES,
    )


def _agy_read_paths(
    tool_name: str,
    args: dict[str, Any],
    *,
    cwd: Path,
    agy_home: Path | str,
    no_read_roots: list[Path] | None,
) -> list[str]:
    """Return clear targets only. No-read roots and credential folders override both read exceptions."""
    if tool_name not in ACTIVE_OUTPUT_READ_TOOLS:
        return []
    # Only the TARGET path counts: a `cwd` argument is never the file read (cwd-only calls get no carve-out), and an
    # ordinary `cwd` next to an exact target does not spoil it. Anything unclear gets no carve-out.
    paths, unclear = _path_args(tool_name, args, include_cwd=False)
    if unclear or not paths:
        return []
    nr = list(no_read_roots or [])
    hard = _hard_roots(nr, _homes(agy_home))
    for p in paths:
        full = p if os.path.isabs(p) else os.path.join(str(cwd), p)
        if _is_protected_path(full, cwd, nr, hard_roots=hard, check_names=False):
            return []
    return paths


def _active_output_read(
    paths: list[str], *, cwd: Path, agy_home: Path | str, active_conversation_id: str,
) -> bool:
    return bool(paths) and all(
        active_output_path_ok(p, cwd=cwd, agy_home=agy_home, active_conversation_id=active_conversation_id)
        for p in paths
    )


def _hansa_mcp_schema_read(paths: list[str], *, cwd: Path, agy_home: Path | str) -> bool:
    return bool(paths) and all(hansa_mcp_schema_path_ok(p, cwd=cwd, agy_home=agy_home) for p in paths)


# ---------------------------------------------------------------------------------------------- the rest


def canonical_hansa_mcp_tool(tool_name: str, args: dict[str, Any] | None) -> str:
    """Return the eager name only for an unambiguous lazy call to one of Hansa's own tools."""
    if tool_name != "call_mcp_tool" or not isinstance(args, dict):
        return tool_name
    if any(not isinstance(key, str) or key not in ("ServerName", "ToolName", "Arguments") for key in args):
        return tool_name
    server, tool = args.get("ServerName"), args.get("ToolName")
    if not isinstance(server, str) or not isinstance(tool, str):
        return tool_name
    if args.get("Arguments") is not None and not isinstance(args["Arguments"], dict):
        return tool_name
    return _LAZY_HANSA_TOOLS.get((server, tool), tool_name)


def _candidate_hansa_mcp_tools(tool_name: str, args: dict[str, Any] | None) -> set[str]:
    """Collect possible Hansa targets for denials and always-ask rules only. Never grant access from this set."""
    if tool_name in _LAZY_HANSA_TOOLS.values():
        return {tool_name}
    if (tool_name or "").strip().lower() != "call_mcp_tool" or not isinstance(args, dict):
        return set()

    servers: set[str] = set()
    tools: set[str] = set()
    non_string_tool = False
    for key, value in args.items():
        if not isinstance(key, str):
            continue
        name = re.sub(r"[^a-z0-9]", "", key.lower())
        if name == "servername" and isinstance(value, str):
            servers.add(value.strip().lower())
        elif name == "toolname":
            if isinstance(value, str):
                tools.add(value.strip().lower())
            else:
                non_string_tool = True

    candidates: set[str] = set()
    if "hansa_helper" in servers:
        candidates.add(MCP_HANSA_HELPER)
    if "hansa_memory" in servers:
        if "memory_search" in tools:
            candidates.add(MCP_MEMORY_SEARCH)
        # Only an unambiguous search rules out a save, including when several keys name a tool.
        if non_string_tool or tools != {"memory_search"}:
            candidates.add(MCP_MEMORY_SAVE)
    return candidates


def _matches_always_ask(tool_name: str, args: dict[str, Any], patterns: list[str]) -> str:
    if not patterns:
        return ""
    # Give each possible target its own prefix for patterns anchored to the tool name.
    candidates = _candidate_hansa_mcp_tools(tool_name, args)
    suffix = f" {_extract_command(args)} {json.dumps(args, ensure_ascii=False)}"
    texts = [f"{tool_name}{suffix}"]
    texts.extend(name + suffix for name in sorted(candidates) if name != tool_name)
    for pat in patterns:
        if not pat:
            continue
        try:
            if any(re.search(pat, text, re.IGNORECASE) for text in texts):
                return pat
        except re.error:
            if any(pat.lower() in text.lower() for text in texts):
                return pat
    return ""


def _matches_allowed_prefix(command: str, prefixes: list[str]) -> bool:
    if not command or not prefixes:
        return False
    if any(c in command for c in "$`\n\r;|&<>()"):
        return False
    stripped = command.strip()
    for pref in prefixes:
        p = (pref or "").strip()
        if not p:
            continue
        if stripped == p or stripped.startswith(p + " "):
            return True
    return False


def _memory_flush_verdict(
    tool_name: str, turn_origin: str, args: dict[str, Any] | None = None,
) -> Tier0Verdict | None:
    """A memory flush turn (or checkpoint) may call the project-memory tools and nothing else (a hard deny, never a
    challenge)."""
    if (turn_origin or "").strip().lower() != MEMORY_FLUSH_ORIGIN:
        return None
    if canonical_hansa_mcp_tool(tool_name, args) in MEMORY_TOOLS:
        return None
    return Tier0Verdict("deny", "A project-memory flush or checkpoint may only call the project-memory tools "
                                "(memory_search, memory_save); do this in a principal turn.")


def _mcp_verdict(
    tool_name: str, role: str, turn_origin: str, args: dict[str, Any] | None = None,
) -> Tier0Verdict | None:
    """Enforce restrictions on every possible target, but approve only exact matches."""
    canonical = canonical_hansa_mcp_tool(tool_name, args)
    candidates = _candidate_hansa_mcp_tools(canonical, args)
    if role != "coordinator":
        if MCP_HANSA_HELPER in candidates:
            return Tier0Verdict("deny", f"Only the coordinator may call `{MCP_HANSA_HELPER}`; helpers cannot recurse.")
        if MCP_MEMORY_SEARCH in candidates:
            return Tier0Verdict("deny", f"Helpers ({role}) do not use the coordinator's project memory.")
        if MCP_MEMORY_SAVE in candidates:
            return Tier0Verdict("deny", f"Helpers ({role}) have read-only project memory access.")
    if MCP_MEMORY_SAVE in candidates and (turn_origin or "").strip().lower() not in MEMORY_SAVE_ORIGINS:
        return Tier0Verdict(
            "deny",
            "Project memory is not saved from an automated [hansa] turn; save it in a principal turn.",
        )
    if canonical == MCP_HANSA_HELPER:
        return Tier0Verdict("auto_approve", "Hansa helper broker MCP tool.")
    if canonical == MCP_MEMORY_SEARCH:
        return Tier0Verdict("auto_approve", "Read-only vendored project-memory search.")
    if canonical == MCP_MEMORY_SAVE:
        return Tier0Verdict("auto_approve", "Vendored project-memory checkpoint save.")
    return None


def _inside(raw: str, cwd: Path, roots: list[Path]) -> bool:
    p = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
    return any(_is_under(p, r) for r in roots)


def _scope_commands(
    args: dict[str, Any],
    cwd: Path,
    *,
    nr: list[Path],
    homes: list[Path],
    allowed_roots: list[Path],
) -> list[tuple[str, Path, _PathScope | None]]:
    """(command, its working folder, its reading scope or None) for each command of a run_command / run_checks call.

    A command whose first word is a reading program (hansa/helper_bash.READERS) but whose paths `_reader_scope`
    cannot read gets an unclear scope (`UNSCOPED_READ`), so it is never approved here."""
    hard = _hard_roots(nr, homes)
    allowed = [_real(r) for r in allowed_roots]
    out: list[tuple[str, Path, _PathScope | None]] = []
    for command, raw_cwd in _extract_command_items(args):
        ccwd = _command_cwd(raw_cwd, cwd, homes)
        scope = _reader_scope(command, ccwd, homes=homes, hard=hard, allowed=allowed, no_read_roots=nr)
        if scope is None:
            words = _shell_words(command)
            if words and words[0] in helper_bash.READERS:
                scope = _PathScope(unclear=UNSCOPED_READ)
        out.append((command, ccwd, scope))
    return out


def evaluate_tier0(
    tool_name: str,
    args: dict[str, Any],
    **kwargs: Any,
) -> Tier0Verdict:
    """Evaluate Tier 0 deterministic policy ($0, <1ms); see `_evaluate_tier0` for the rules.

    Every reason is sanitized (secret-looking values redacted, control characters removed, length capped) so a
    Tier-0 verdict never carries raw argument contents to the model, the audit log or a status view."""
    v = _evaluate_tier0(tool_name, args if isinstance(args, dict) else {}, **kwargs)
    return Tier0Verdict(v.decision, sanitize_tier0_reason(v.reason), v.source,
                        challengeable=v.challengeable and v.decision == "deny",
                        cacheable=v.cacheable)


def _evaluate_tier0(
    tool_name: str,
    args: dict[str, Any],
    *,
    role: str,
    turn_origin: str,
    cwd: Path,
    desk_root: Path,
    authorized_repos: list[Path],
    no_read_roots: list[Path] | None = None,
    always_ask_patterns: list[str] | None = None,
    allow_command_prefixes: list[str] | None = None,
    agy_home: Path | str | None = None,
    active_conversation_id: str = "",
) -> Tier0Verdict:
    """Evaluate Tier 0 deterministic policy ($0, <1ms).

    Returns Tier0Verdict with decision in:
    - "auto_approve": safe by deterministic rule, skip LLM classifier and human prompt
    - "deny": blocked immediately with feedback to the model. With `challengeable` False it is the hard floor
      (never overridable, no DenialChallenge); an explicit `always_ask_patterns` match is a challengeable
      deny (non-blocking: the service registers a DenialChallenge the Principal may lift once with `/approve`).
    No verdict ever asks a human interactively.
    - "review": forward to Tier 1 cache / Tier 2 LLM classifier (`cacheable` False: never kept in Tier 1)

    `agy_home` is the coordinator's Antigravity HOME and `active_conversation_id` the coordinator's
    active conversation (from the runtime, never from the model). The home identifies Hansa's lazy MCP
    schemas. Reading truncated output also requires the active conversation ID.
    """
    low = (tool_name or "").lower()
    norm_role = (role or "coordinator").strip().lower()
    nr = no_read_roots or []
    homes = _homes(agy_home)
    # every turn that is not the Principal's (an automated [hansa] notification, a recap, a memory flush, a keepalive,
    # "system", ...) is untrusted alike; only the memory flush keeps memory_save trusted (_mcp_verdict)
    is_untrusted = (turn_origin or "").strip().lower() != PRINCIPAL_ORIGIN

    # 1. Hard-block native Antigravity subagent / swarm / workflow tools in all Hansa roles
    if low in NATIVE_SUBAGENT_TOOLS:
        if norm_role == "coordinator":
            return Tier0Verdict(
                "deny",
                f"Native `{tool_name}` is disabled under Hansa. Use the `hansa_helper` MCP tool "
                "(role='scout'|'reviewer'|'operator') so helper model, effort, and permissions are enforced.",
            )
        return Tier0Verdict(
            "deny",
            f"Helpers ({norm_role}) may not spawn subagents or call `{tool_name}`.",
        )

    # 1b. A memory flush turn calls the project-memory tools only; any other tool is a hard deny on it
    flush = _memory_flush_verdict(tool_name or "", turn_origin, args)
    if flush is not None:
        return flush

    # 2. Hard denials cover ambiguous Hansa MCP calls. Exact approvals wait for the always_ask check (7).
    fast: Tier0Verdict | None = None
    mcp = _mcp_verdict(tool_name or "", norm_role, turn_origin, args)
    if mcp is not None:
        if mcp.decision != "auto_approve":
            return mcp
        fast = mcp

    if fast is None and norm_role == "coordinator" and agy_home:
        paths = _agy_read_paths(tool_name, args, cwd=cwd, agy_home=agy_home, no_read_roots=nr)
        # 2b. Only the active conversation's own truncated output.
        if _active_output_read(paths, cwd=cwd, agy_home=agy_home, active_conversation_id=active_conversation_id):
            fast = Tier0Verdict("auto_approve", "Read of the active conversation's own truncated tool output.")
        # 2c. The coordinator may need the schema before calling a lazy Hansa MCP tool.
        elif _hansa_mcp_schema_read(paths, cwd=cwd, agy_home=agy_home):
            fast = Tier0Verdict("auto_approve", "Read of a Hansa MCP schema or instructions.")

    # 3. Protected action / self-modification / secrets hard floor (never overridden). Two coordinator carve-outs,
    # aligned with Claude Code's coordinator permissions (hansa/cli.py::permissions): reading the desk's own
    # settings.json, and (Principal turns only) editing the desk's own CLAUDE.md / AGENTS.md through Tier-2 review.
    instruction_edit = fast is None and norm_role == "coordinator" and not is_untrusted and desk_instruction_edit(
        tool_name, args, cwd=cwd, desk_root=desk_root, authorized_repos=authorized_repos,
        no_read_roots=nr, agy_home=agy_home,
    )
    if fast is None and not instruction_edit:
        prot_why = protected_action(
            tool_name, args, cwd=cwd, no_read_roots=nr, desk_root=desk_root,
            authorized_repos=authorized_repos, agy_home=agy_home,
            allow_desk_settings_read=norm_role == "coordinator",
        )
        if prot_why:
            return Tier0Verdict(
                "deny",
                f"Protected action blocked: {prot_why}. Automatic changes or access to protected configs/secrets are forbidden.",
            )

    allowed_roots = [desk_root, *authorized_repos]

    # 4. Strict deterministic read-only boundary for scout and reviewer helpers ($0 LLM cost): every denial is hard;
    # an approval is held until the always_ask check (7) has run.
    def read_only_helper() -> Tier0Verdict:
        if low in READ_ONLY_TOOLS:
            paths, unclear = _path_args(tool_name, args)
            if unclear or (not paths and low not in PATHLESS_FILE_TOOLS):
                return Tier0Verdict(
                    "deny",
                    f"Read-only helper ({norm_role}) file tools must name their target with a known path argument.",
                )
            if all(_inside(p, cwd, allowed_roots) for p in paths):
                return Tier0Verdict("auto_approve", f"Read-only {norm_role} tool inside authorized roots.")
            return Tier0Verdict(
                "deny",
                f"Read-only helper ({norm_role}) may only read inside the desk or configured lane repositories.",
            )
        if low in COMMAND_TOOLS:
            cmds = _extract_commands(args)
            if not cmds:
                return Tier0Verdict(
                    "deny",
                    f"hansa: {norm_role} helper only reads; empty or unparseable command payload is denied.",
                )
            for c in cmds:
                # helper_bash.refusal's text can quote the command's own arguments (a `hansa decide` title, ...):
                # it only decides; the reason is a fixed message that never echoes supplied arguments (F-16).
                if helper_bash.refusal(c):
                    return Tier0Verdict(
                        "deny",
                        f"hansa: {norm_role} helper only reads, so it runs reading commands only; "
                        "ask the coordinator to have it done.",
                    )
            for _c, _ccwd, scope in _scope_commands(args, cwd, nr=nr, homes=homes, allowed_roots=allowed_roots):
                if desk_pin_refusal(_c, cwd=_ccwd, desk_root=desk_root):
                    return Tier0Verdict("deny", f"Read-only helper ({norm_role}) works on this desk only. "
                                                + DESK_MISMATCH_REASON)
                unclear = scope.unclear if scope is not None and scope.unclear else (
                    ODD_GLOB if _odd_glob(_c) else "")
                if unclear:
                    return Tier0Verdict(
                        "deny",
                        f"Read-only helper ({norm_role}) runs only reading commands whose paths can be checked "
                        f"({unclear}).",
                    )
                if scope is not None and scope.outside:
                    return Tier0Verdict(
                        "deny",
                        f"Read-only helper ({norm_role}) may only read inside the desk or configured lane "
                        "repositories (a path outside them).",
                    )
            return Tier0Verdict("auto_approve", f"Read-only {norm_role} shell command verified by helper_bash.")
        return Tier0Verdict(
            "deny",
            f"hansa: {norm_role} helper is strictly read-only; tool `{tool_name}` is not permitted.",
        )

    if fast is None and norm_role in ("scout", "reviewer"):
        helper_verdict = read_only_helper()
        if helper_verdict.decision != "auto_approve":
            return helper_verdict
        fast = helper_verdict

    # 5. Hansa architectural guard: coordinator & operator never change lane repos or the desk's lane worktrees
    # (desk/worktrees/<lane>/) directly, by file tool or by shell command; workers do (operator.md:14)
    lane_trees = [*authorized_repos, Path(desk_root) / "worktrees"]
    if fast is None and norm_role in ("coordinator", "operator") and low in WRITE_EDIT_TOOLS:
        paths = _path_args(tool_name, args)[0]
        for raw in paths:
            p = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
            for repo in lane_trees:
                if _is_under(p, repo):
                    return Tier0Verdict(
                        "deny",
                        f"Hansa {norm_role} does not edit lane repository files directly. "
                        "Dispatch a worker task via `hansa add` instead.",
                    )
    if fast is None and norm_role in ("coordinator", "operator") and low in COMMAND_TOOLS:
        for command, raw_cwd in _extract_command_items(args):
            ccwd = _command_cwd(raw_cwd, cwd, homes)
            if _hansa_rest(command) is None and _lane_shell_write(command, ccwd, lane_trees=lane_trees, homes=homes):
                return Tier0Verdict(
                    "deny",
                    f"Hansa {norm_role} does not change lane repository or worktree files with shell commands. "
                    "Dispatch a worker task via `hansa add` instead.",
                )

    # 6. Untrusted [hansa] turn boundary: never answer (yes/no) or stop (--stop) a release from an automated turn;
    # the coordinator's plain request, list or --show passes on to the hansa allow-list (10), as on Claude Code; a
    # helper's (operator's) hansa release is always refused; a hansa release in a chained, wrapped or expanded command
    # is refused whole. Each command is read with its own working folder and the desk root (--desk <this desk>).
    if is_untrusted and low in COMMAND_TOOLS:
        for command, raw_cwd in _extract_command_items(args):
            why = _untrusted_release_reason(command, cwd=_command_cwd(raw_cwd, cwd, homes), desk_root=desk_root,
                                            role=norm_role)
            if why:
                return Tier0Verdict("deny", why)

    # 7. User explicit always_ask patterns: never auto-approved by Tier 0, 1 or 2. Checked after every hard deny
    # above (so a challenge is never offered for an action the hard floor refuses) and before every Tier-0
    # approval (MCP tools, the active-output read, read-only helpers and the fast paths below). The deny is
    # challengeable: the service registers a DenialChallenge and the Principal may allow one exact retry.
    ask_pat = _matches_always_ask(tool_name, args, always_ask_patterns or [])
    if ask_pat:
        return Tier0Verdict(
            "deny",
            f"Explicit always_ask policy matched ({ask_pat}), so this action is never run automatically. "
            "Do not retry it through another tool or script. The Principal may inspect it with `/approval` and "
            "allow one identical retry with `/approve`; otherwise record what you need with `hansa ask` and "
            "continue other safe work.",
            source="config",
            challengeable=True,
        )
    if fast is not None:
        return fast

    # 8. Tier 0 safe read-only fast-path inside desk + authorized repos ($0)
    if low in READ_ONLY_TOOLS:
        paths, unclear = _path_args(tool_name, args)
        if unclear or (not paths and low not in PATHLESS_FILE_TOOLS):
            return Tier0Verdict("review", "File tool without a recognizable path argument requires review.")
        if all(_inside(p, cwd, allowed_roots) for p in paths):
            return Tier0Verdict("auto_approve", "Safe read-only tool within authorized desk/repo roots.")
        return Tier0Verdict("review", "Read outside desk/authorized repos requires review.")

    # 9. Tier 0 safe in-workspace edits (desk notes/ only; lane repos denied above, other paths reviewed)
    if low in WRITE_EDIT_TOOLS:
        paths, unclear = _path_args(tool_name, args)
        if unclear or not paths:
            return Tier0Verdict("review", "File tool without a recognizable path argument requires review.")
        if instruction_edit:
            return Tier0Verdict(
                "review",
                "Edit of the desk's own instruction file (CLAUDE.md / AGENTS.md) on a Principal turn requires "
                "classifier review; if it is denied, the Principal may allow one identical retry with `/approve`.",
                cacheable=False,
            )
        notes_dir = desk_root / "notes"
        if norm_role == "coordinator" and paths and all(_is_under((cwd / p) if not os.path.isabs(p) else Path(p), notes_dir) for p in paths):
            return Tier0Verdict("auto_approve", "Routine coordinator edit inside desk notes/.")
        if norm_role == "operator" and not is_untrusted and paths:
            if all(_is_under((cwd / p) if not os.path.isabs(p) else Path(p), notes_dir) for p in paths):
                return Tier0Verdict("auto_approve", "Operator edit inside desk notes/.")
        return Tier0Verdict("review", "File modification outside fast-path requires classifier review.")

    # 10. Tier 0 safe shell commands: reading commands inside the desk/repos, hansa's allow-list, allow prefixes
    if low in COMMAND_TOOLS:
        scoped = _scope_commands(args, cwd, nr=nr, homes=homes, allowed_roots=allowed_roots)
        if not scoped:
            return Tier0Verdict("review", "Shell command with side effects requires classifier review.")
        verdicts: list[Tier0Verdict] = []
        for c, ccwd, scope in scoped:
            if desk_pin_refusal(c, cwd=ccwd, desk_root=desk_root):
                hv = classify_hansa_command(c, untrusted=is_untrusted, cwd=ccwd, desk_root=desk_root,
                                            role=norm_role)
                verdicts.append(hv if hv is not None else Tier0Verdict("review", DESK_MISMATCH_REASON))
                continue
            if not helper_bash.refusal(c):
                if scope is not None and scope.unclear:
                    verdicts.append(Tier0Verdict(
                        "review", f"Reading command whose paths Tier 0 cannot check ({scope.unclear}) requires review.",
                    ))
                elif scope is not None and scope.outside:
                    verdicts.append(Tier0Verdict(
                        "review",
                        "Reading command outside the desk and lane repositories (a path outside them) requires review.",
                    ))
                else:
                    verdicts.append(Tier0Verdict("auto_approve", "Read-only command verified by helper_bash."))
                continue
            if scope is not None and scope.unclear:
                # a reading command behind NAME=VALUE or env (`RIPGREP_CONFIG_PATH=FILE rg ...`): never approved here,
                # not even by an allow_command_prefixes entry
                verdicts.append(Tier0Verdict(
                    "review", f"Reading command whose paths Tier 0 cannot check ({scope.unclear}) requires review.",
                ))
                continue
            hv = classify_hansa_command(c, untrusted=is_untrusted, cwd=ccwd, desk_root=desk_root,
                                        role=norm_role)
            if hv is not None:
                verdicts.append(hv)
                continue
            if not is_untrusted and _matches_allowed_prefix(c, allow_command_prefixes or []):
                verdicts.append(Tier0Verdict("auto_approve", "Matched configured allow_command_prefixes."))
                continue
            verdicts.append(Tier0Verdict("review", "Shell command with side effects requires classifier review."))
        if any(v.decision == "auto_approve" for v in verdicts) and any(_odd_glob(c) for c, _ccwd, _s in scoped):
            # a glob the floor cannot match as the shell does: never approved here (hansa's allow-list and an
            # allow_command_prefixes entry included); a deny above still wins
            verdicts.append(Tier0Verdict("review", f"Command with {ODD_GLOB} requires review."))
        for want in ("deny", "review"):
            for v in verdicts:
                if v.decision == want:
                    return v
        if all(v.reason == verdicts[0].reason for v in verdicts):
            return verdicts[0]
        return Tier0Verdict("auto_approve", "Every command is safe by a Tier-0 rule.")

    # 11. Everything else (external MCP tools, web fetch, browser, etc.) goes to Tier 1/2
    return Tier0Verdict("review", f"Tool `{tool_name}` requires classifier review.")
