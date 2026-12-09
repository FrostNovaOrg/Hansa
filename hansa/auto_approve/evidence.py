"""Trusted vs untrusted approval evidence packaging with transitive Read tracing.

Directly ported from FrostNovaOrg/AutoKimi (`classifier.ts`) with Hansa extensions:
- Deterministic SHA-256 `evidence_fingerprint(tool, args, cwd)`
- Strict separation of trusted authorization (`genuine_user_requests`,
  `verified_one_time_user_approval`, `verified_human_approvals`, `human_question_answers`)
  from untrusted behavioral evidence (`prior_actions_untrusted`, `prior_read_results_untrusted`,
  `verification_results_untrusted`, `delegation_untrusted`, `turn_origin`).
- `delegation_untrusted`: model-authored delegation context (helper briefs) kept apart from the
  Principal's genuine requests; it never grants authorization.
- Secret redaction (`redact_secrets_text`, `redact_value`, `redact_evidence_json`) for anything
  leaving the process (external HTTP classifiers, public status views).
- `executes_local_code`: shell calls that run interpreters, local scripts or package/build runners,
  whose approval depends on file contents and so is never served from the Tier-1 cache.
- `tier1_cache_state`: also keeps programs found on PATH out of the cache when they are scripts (`#!`)
  or live in a user-writable place, and binds every other program's file identity into the cache key.
- `tier1_cache_state` also binds the content (SHA-256) of every file the command names (a `<` redirection, an
  `@file` argument, any argument that is an existing file), so a cached review misses once an input file changes;
  a command whose input cannot be pinned down (a folder, a glob that matches, `$VAR`, `cd`) is not cached.
- Transitive `Read` result tracing: when a command invokes `npm test` or a local script,
  includes complete `read_file`/`view_file` contents of that script, `package.json`, and any
  transitively imported local files (marking `complete: true/false`).
- An earlier read is shown only while the file still holds what was read (the SHA-256 taken when the read was
  recorded equals the file's now). A read whose file changed, is gone or cannot be checked again is left out and
  listed in `prior_reads_stale_untrusted`; a protected path is never opened to check it.
- Never silently truncates `pending_action` or `genuine_user_requests`: raises
  `EvidenceBudgetError` (fail-closed) when base + pending exceeds `max_chars`.
"""
from __future__ import annotations

import errno
import fnmatch
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..acp_host.session_driver import ToolCallRecord

PKG_CMD_RE = re.compile(r"(?:^|[\s;&|])(?:npm|pnpm|yarn|uv|pytest|poetry)(?:\s|$)")
MAX_DELEGATION_ITEMS = 4
MAX_DELEGATION_CHARS = 4000
VERIF_CMD_RE = re.compile(
    r"(?:^|[\s;&|])(?:npm\s+(?:run\s+)?(?:test|check|build|lint)|pytest|python3?\s+-m\s+unittest)(?:\s|$)"
)


class EvidenceBudgetError(ValueError):
    """Raised when required trusted authorization or pending action exceeds max_chars."""


# ---------------------------------------------------------------------------------------------- redaction

# A key whose value is a credential (compared case-insensitively, anywhere in the key).
SECRET_KEY_RE = re.compile(
    r"(?:token|secret|passw(?:or)?d|passphrase|api[_-]?key|apikey|credential|cookie|authorization|auth[_-]?header|"
    r"private[_-]?key|access[_-]?key|session[_-]?key|client[_-]?secret|bearer|csrf)",
    re.IGNORECASE,
)
# Secret options and assignments. Each regex matches the KEY and its separator only and ends right before the value
# (a lookahead requires one to start there); the value's extent is found by `_secret_value_end`, never by a regex, so
# a quoted value can end on a later line only when `_quoted_value_end` accepts that line's quote as its closing one.
_SECRET_WORDS = r"(?:token|secret|passw(?:or)?d|api_?key|apikey|credential|auth)"
_FLAG_SECRET_WORDS = r"(?:token|secret|passw(?:or)?d|api-?key|apikey|credential|auth)"
_ENV_SECRET_KEY = r"\b(?!authorization\b)([A-Za-z0-9_]*" + _SECRET_WORDS + r"[A-Za-z0-9_]*)(\s*[:=]\s*)"
_FLAG_SECRET_KEY = r"(--?[A-Za-z0-9-]*" + _FLAG_SECRET_WORDS + r"[A-Za-z0-9-]*)(=|\s+)"
_CLI_AUTH_KEY = r"(?<![\w-])(-[uU]|--user|--proxy-user|--http-user|--proxy-auth)"
_VALUE_START = r"(?=[^\s&;|])"
# NAME_WITH_TOKEN=value (environment-style assignments, including inside commands).
_ENV_SECRET_RE = re.compile(r"(?i)" + _ENV_SECRET_KEY + _VALUE_START)
# --password value / --api-key=value / -p=value style command-line options.
_FLAG_SECRET_RE = re.compile(r"(?i)" + _FLAG_SECRET_KEY + _VALUE_START)
# scheme://user:password@host
_URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@'\"]+):([^/\s@'\"]+)@")
# Authorization / Proxy-Authorization header values (Basic, Bearer, Token, Digest, ...), as text or as a JSON pair.
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)"
    r"(?:(basic|bearer|token|digest|negotiate|ntlm|aws4-hmac-sha256)\s+)?"
    r"([^\s\"'\\][^\"'\\\r\n]*)"
)
# CLI auth options (curl/wget/httpie style): -u, -U, --user, --proxy-user, --http-user, --proxy-auth, with the value
# after a space, after `=`, or stuck to a short option (-uuser:pass). Their value is a credential (`user:password`
# or a standalone token) and is redacted, except `-u` given to a program whose -u means something else (sort -u,
# git push -u, diff -u, ...) with a value holding no colon.
_CLI_AUTH_RE = re.compile(_CLI_AUTH_KEY + r"(=|\s+|(?=[^\s=-]))" + _VALUE_START)
# A line that ENDS with a credential key and separator (the quote after it opens a new value, never closes one).
_CREDENTIAL_PREFIX_END_RES = (
    re.compile(r"(?i)" + _ENV_SECRET_KEY + r"\Z"),
    re.compile(r"(?i)" + _FLAG_SECRET_KEY + r"\Z"),
    re.compile(_CLI_AUTH_KEY + r"(=|[ \t]+)?\Z"),
)
_LINE_BREAKS = "\r\n"
# Characters that may follow a genuine closing quote (or the end of the text).
_CLOSE_QUOTE_FOLLOWERS = frozenset(" \t\r\n;&|)<>`")
_BARE_VALUE_RE = re.compile(r"[^\s'\"&;|]+")
CLI_AUTH_OPTIONS = frozenset({"-u", "-U", "--user", "--proxy-user", "--http-user", "--proxy-auth"})
# Programs whose `-u` is not a credential option (its value is kept unless it holds a colon).
NON_AUTH_U_PROGRAMS = frozenset({
    "diff", "sort", "git", "python", "pytest", "ls", "cp", "mv", "tar", "uniq", "tee", "ln", "chmod", "date",
    "uname", "id", "make", "ruff", "rg", "grep", "set", "sh", "bash", "zsh", "cat", "head", "tail", "touch",
})
# Command wrappers: the program they run is the effective command of their segment. Each maps to its options that
# take a separate value (so the value is not mistaken for the wrapped program).
_WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "-C", "-S", "-P", "--unset", "--chdir", "--split-string"}),
    "sudo": frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group",
                       "--chdir", "--host", "--prompt", "--role", "--type", "--other-user", "--command-timeout"}),
    "doas": frozenset({"-u", "-C"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "nohup": frozenset(),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "time": frozenset({"-f", "-o", "--format", "--output"}),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
}
_DURATION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[smhd]?$")
# A flag whose separate next argv element is a secret (`--password VALUE`, `--token VALUE`, ...).
_SECRET_FLAG_WORD_RE = re.compile(
    r"(?i)^--?[A-Za-z0-9-]*(?:token|secret|passw(?:or)?d|passphrase|api-?key|apikey|credential|auth)[A-Za-z0-9-]*$"
)
REDACTED = "<redacted>"


def _effective_program(words: list[str]) -> str:
    """The program a command segment runs, given the segment's words up to (not including) an option.

    Leading NAME=value assignments are skipped, and so are command wrappers (env, sudo, doas, nice, nohup, timeout,
    time, command, exec, stdbuf) with their options and option values: `env LC_ALL=C curl` runs curl. '' when the
    words name no program yet (e.g. the option belongs to a wrapper itself): callers then treat it as unknown."""
    i, n = 0, len(words)
    while i < n:
        w = words[i]
        if "=" in w and not w.startswith(("=", "-")) and "/" not in w.split("=", 1)[0]:
            i += 1  # NAME=value prefix
            continue
        prog = _program_name(w)
        if prog not in _WRAPPER_VALUE_OPTIONS:
            return prog
        value_opts = _WRAPPER_VALUE_OPTIONS[prog]
        i += 1
        while i < n and words[i].startswith("-") and words[i] != "-":
            opt = words[i]
            i += 1
            if opt == "--":
                break
            if opt in value_opts:
                i += 1  # its separate value
        if prog == "timeout" and i < n and _DURATION_RE.match(words[i]):
            i += 1  # timeout's duration
    return ""


def _segment_program(text: str, pos: int) -> str | None:
    """The effective program of the shell command segment of `text` that holds position `pos`; None when the text
    before `pos` cannot be parsed (an unclosed quote, or `pos` inside quotes): callers then fail closed.

    The text before `pos` is scanned with shell quoting rules: the segment starts after the last UNQUOTED operator
    character (`();<>|&`, newline) or backtick, so an operator character inside quotes never splits it. The segment
    is then split into words by `_shell_lex_words` (shlex, posix), never on bare whitespace, so a quoted value such
    as `env -C './daily sort'` or `JOB_NAME='nightly sort'` stays one word."""
    prefix = text[:pos]
    start = 0
    quote = ""
    i, n = 0, len(prefix)
    while i < n:
        c = prefix[i]
        if c == "\\" and quote != "'":
            i += 2  # an escaped character is never a quote or an operator
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in ("'", '"'):
            quote = c
        elif c in _SHELL_OPERATOR_CHARS or c == "`":
            start = i + 1
        i += 1
    if quote:
        return None
    try:
        words = _shell_lex_words(prefix[start:])
    except ValueError:
        return None
    return _effective_program(words)


def _argv_program(argv: list[Any] | tuple[Any, ...], index: int) -> str:
    """The effective program owning argv element `index`.

    An argv list holds already-tokenized execve arguments of ONE program: no element is a shell operator and none is
    split on shell characters (`['diff', '-L', 'a|b', ...]` is diff's label), so the program is resolved from the
    list's start, skipping NAME=value words and command wrappers with their options."""
    return _effective_program([w for w in argv[:index] if isinstance(w, str)])


def _auth_value_is_secret(option: str, value: str, program: str | None) -> bool:
    """Whether the value of auth option `option` is a credential. `-u` keeps its value only when it holds no colon
    AND its owning program is known (not None) and in NON_AUTH_U_PROGRAMS; every other auth option is redacted."""
    if option != "-u":
        return True
    return ":" in value or program is None or program not in NON_AUTH_U_PROGRAMS


def _quote_index(text: str, q: str, start: int, *, same_line: bool) -> int:
    """Index of the first quote `q` at or after `start` (a backslash-escaped `\\"` inside double quotes is skipped), or
    -1. With `same_line`, the search stops at the first CR or LF (an escape never carries it past a line break)."""
    i, n = start, len(text)
    while i < n:
        c = text[i]
        if same_line and c in _LINE_BREAKS:
            return -1
        if c == "\\" and q == '"' and i + 1 < n and text[i + 1] not in _LINE_BREAKS:
            i += 2
            continue
        if c == q:
            return i
        i += 1
    return -1


# Characters after which an unquoted `#` starts a shell word (and so a comment): whitespace and shell delimiters.
_WORD_BREAK_CHARS = frozenset(" \t\r\n;&|()<>")


def _quotes_balanced(text: str) -> bool:
    """Whether `text` leaves no quote open, read with shell quoting rules: a single quote opens a literal string
    closed only by the next single quote; a double quote opens a string closed by the next unescaped double quote; a
    backslash outside single quotes escapes the next character. A quote character inside an opposite-quoted string is
    literal (`echo 'say "hi'` leaves nothing open), so it never counts toward the other kind's balance.

    As in POSIX sh, an unquoted, unescaped `#` at the start of a word (start of text, or after whitespace or one of
    `;&|()<>`) starts a comment up to the next CR or LF, so a quote inside a comment (`# don't print it`) is ignored.
    A backslash-newline continuation keeps the word-start state it follows. A `#` inside quotes, escaped (`\\#`) or
    in the middle of a word (`foo#bar`) is not a comment."""
    quote = ""
    word_start = True
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif quote == '"':
            if c == "\\":
                i += 2  # escaped character inside double quotes
                continue
            if c == '"':
                quote = ""
        elif c == "\\":
            if text.startswith("\r\n", i + 1):
                i += 3  # line continuation: the word-start state is kept
                continue
            if i + 1 < n and text[i + 1] in _LINE_BREAKS:
                i += 2
                continue
            word_start = False  # an escaped character is part of a word
            i += 2
            continue
        elif c == "#" and word_start:
            while i < n and text[i] not in _LINE_BREAKS:
                i += 1  # a comment: skip to (not past) the line break
            continue
        elif c in ("'", '"'):
            quote = c
            word_start = False
        else:
            word_start = c in _WORD_BREAK_CHARS
        i += 1
    return quote == ""


def _ends_word_after_quote(text: str, k: int) -> bool:
    """Whether the text at `k`, right after a candidate closing quote, ends the shell word: the end of the text,
    whitespace or a shell delimiter (`_CLOSE_QUOTE_FOLLOWERS`), or a backslash-newline line continuation."""
    if k >= len(text) or text[k] in _CLOSE_QUOTE_FOLLOWERS:
        return True
    return text[k] == "\\" and k + 1 < len(text) and text[k + 1] in _LINE_BREAKS


def _is_multiline_closing_quote(text: str, q: str, j: int) -> bool:
    """Whether quote `q` at `j`, the first one on a line after the line its value opened on, genuinely closes that
    value: it is followed by the end of the text, whitespace or a shell delimiter; the text after it leaves neither a
    single nor a double quote open (`_quotes_balanced`); and its own line does not end with a credential key right
    before it (then it opens a new value). A redirection (`<`, `>`), a closing backtick, or a backslash-newline
    continuation (LF, CRLF or CR) attached to the quote also ends the word; a backslash before anything else (or at
    the end of the text) does not."""
    if not _ends_word_after_quote(text, j + 1):
        return False
    if not _quotes_balanced(text[j + 1:]):
        return False
    line_start = max(text.rfind("\n", 0, j), text.rfind("\r", 0, j)) + 1
    line_prefix = text[line_start:j]
    return not any(rx.search(line_prefix) for rx in _CREDENTIAL_PREFIX_END_RES)


def _quoted_value_end(text: str, start: int) -> int:
    """End (exclusive) of the quoted value whose opening quote is at `start`.

    (a) A closing quote on the same line ends it right after that quote. (b) Otherwise the first matching quote on a
    later line ends it only when `_is_multiline_closing_quote` accepts it (a closed multiline value is redacted as a
    whole); else the opening quote is unclosed and the value ends at the first CR or LF, so the next line is scanned
    on its own (a credential there is redacted by its own match, and a normal quoted line is left whole)."""
    q = text[start]
    close = _quote_index(text, q, start + 1, same_line=True)
    if close >= 0:
        return close + 1
    eol = start + 1
    while eol < len(text) and text[eol] not in _LINE_BREAKS:
        eol += 1
    if eol >= len(text):
        return len(text)
    j = _quote_index(text, q, eol, same_line=False)
    if j >= 0 and _is_multiline_closing_quote(text, q, j):
        return j + 1
    return eol


def _secret_value_end(text: str, start: int) -> int:
    """End (exclusive) of the secret value starting at `start`: a quoted value (`_quoted_value_end`) or a bare word.

    A value an earlier pass already replaced by REDACTED (`--password=` is masked by the env pass, then seen again by
    the flag pass) ends right after the marker when the word ends there, so an attached redirection or continuation
    (`<redacted>>log.txt`) is not swallowed; a marker followed by more word characters is still one bare value."""
    end = start + len(REDACTED)
    if text.startswith(REDACTED, start) and _ends_word_after_quote(text, end):
        return end
    if text[start] in ("'", '"'):
        return _quoted_value_end(text, start)
    m = _BARE_VALUE_RE.match(text, start)
    return m.end() if m else start


def _secret_value_edits(rx: re.Pattern[str], text: str, replace: Any) -> list[tuple[int, int, int, str, int]]:
    """The substitutions of a key-only regex, as `_Redaction.apply` takes them: each match is extended by its value
    (`_secret_value_end`), and `replace(match, value)` gives (characters kept at the start, placeholder), or None to
    keep the key and value as written. Matches never overlap a replaced value."""
    edits: list[tuple[int, int, int, str, int]] = []
    pos = 0
    while True:
        m = rx.search(text, pos)
        if m is None:
            break
        vstart = m.end()
        vend = _secret_value_end(text, vstart)
        if vend <= vstart:  # no value after all: keep the text and look further on
            pos = vstart + 1
            continue
        rule = replace(m, text[vstart:vend])
        if rule is not None:
            edits.append((m.start(), vend, rule[0], rule[1], 0))
        pos = vend
    return edits


class _Redaction:
    """Text under redaction, with a mark for each character saying whether it is the original's, so that each
    substitution counts the original characters it hides (a placeholder an earlier pass put in, swallowed by a later
    one, hides nothing more; a placeholder-shaped string that was in the original counts like any other text)."""

    __slots__ = ("text", "original", "spans", "hidden")

    def __init__(self, text: str) -> None:
        self.text = text
        self.original = bytearray(b"\x01") * len(text)
        self.spans = 0  # substitutions that hid at least one original character
        self.hidden = 0  # the original characters they hid

    def apply(self, edits: list[tuple[int, int, int, str, int]]) -> None:
        """Make the substitutions (start, end, head, placeholder, tail), in order and not overlapping: the head
        characters at the start of text[start:end] and the tail characters at its end are kept, the rest is replaced
        by the placeholder."""
        if not edits:
            return
        out: list[str] = []
        marks = bytearray()
        pos = 0
        for start, end, head, placeholder, tail in edits:
            cut_from, cut_to = start + head, end - tail
            out.append(self.text[pos:cut_from])
            marks += self.original[pos:cut_from]
            out.append(placeholder)
            marks += bytes(len(placeholder))
            hidden = self.original[cut_from:cut_to].count(1)
            if hidden:
                self.spans += 1
                self.hidden += hidden
            pos = cut_to
        out.append(self.text[pos:])
        marks += self.original[pos:]
        self.text = "".join(out)
        self.original = marks

    def sub(self, rx: re.Pattern[str], rule: Any) -> None:
        """Like rx.sub, with rule(match) giving (characters kept at the start, placeholder[, characters kept at the
        end]), or None to keep the match as written."""
        edits = []
        for m in rx.finditer(self.text):
            r = rule(m)
            if r is not None:
                edits.append((m.start(), m.end(), r[0], r[1], r[2] if len(r) > 2 else 0))
        self.apply(edits)


def _auth_header_rule(m: re.Match[str]) -> tuple[int, str]:
    if m.group(2):  # the scheme is kept, with one space after it
        return m.end(2) - m.start(), f" {REDACTED}"
    return m.end(1) - m.start(), REDACTED


def _redact_secrets(text: str) -> _Redaction:
    from ..project_memory.store import PRIVATE_BLOCK_RE, REDACTION_PASSES

    r = _Redaction(text)
    r.sub(PRIVATE_BLOCK_RE, lambda _m: (0, "[private-redacted]"))
    r.sub(_URL_USERINFO_RE, lambda m: (m.end(2) - m.start() + 1, REDACTED, 1))  # scheme://user: kept, then @
    r.sub(_AUTH_HEADER_RE, _auth_header_rule)
    cli_text = r.text
    r.apply(_secret_value_edits(
        _CLI_AUTH_RE, cli_text,
        lambda m, value: (len(m.group(0)), REDACTED)
        if _auth_value_is_secret(m.group(1), value, _segment_program(cli_text, m.start())) else None))
    r.apply(_secret_value_edits(_ENV_SECRET_RE, r.text, lambda m, _v: (len(m.group(0)), REDACTED)))
    r.apply(_secret_value_edits(_FLAG_SECRET_RE, r.text, lambda m, _v: (len(m.group(0)), REDACTED)))
    for pattern, rule in REDACTION_PASSES:  # project memory's redact_text, pass by pass
        r.sub(pattern, rule)
    return r


def redact_secrets_text(text: str) -> str:
    """Redact secret-looking values (keys, tokens, passwords, private keys, URL credentials) in free text.

    The quote-aware structured redactors (URL userinfo, auth headers, CLI auth options, env assignments, secret flags)
    run on the text as given, BEFORE project memory's pattern redaction: that one replaces `KEY="long-value` without
    its closing quote, which would hide the opening quote of a closed multiline value from `_quoted_value_end` and
    leave its continuation lines visible. `<private>` blocks are masked first so no structured match can run across
    their closing tag."""
    if not text:
        return ""
    return _redact_secrets(str(text)).text


REDACT_MAX_DEPTH = 12
NESTED_OMITTED = "[nested value omitted]"


@dataclass
class RedactionReport:
    """What redact_value changed, for a view that must say so (the text the Principal reads before a grant).

    replaced: values or spans put in place by a placeholder (a secret-named key's whole value, an argv secret, or a
    span of text: a private block, a private-key block, a value after a secret-looking variable or option, ...);
    hidden_chars: the characters of the original those placeholders stand for; reserialised: JSON text shown
    re-serialised, not as it was written; nesting_cut: values deeper than REDACT_MAX_DEPTH levels, left out."""

    replaced: int = 0
    hidden_chars: int = 0
    reserialised: int = 0
    nesting_cut: int = 0

    def note_value(self, original: Any) -> None:
        self.replaced += 1
        self.hidden_chars += len(original) if isinstance(original, str) else len(
            json.dumps(original, ensure_ascii=False, default=str))

    def note_text(self, redaction: _Redaction) -> None:
        # counted inside each substitution, never from the text's length or the placeholders it holds
        self.replaced += redaction.spans
        self.hidden_chars += redaction.hidden


def redact_value(value: Any, *, max_str: int | None = None, _depth: int = 0,
                 report: RedactionReport | None = None) -> Any:
    """A copy of a JSON-like value with secret-named keys masked and every string passed through
    `redact_secrets_text` (optionally capped at `max_str` characters). With a report, records what was replaced,
    re-serialised or left out (the returned value is the same either way)."""
    if _depth > REDACT_MAX_DEPTH:
        if report is not None:
            report.nesting_cut += 1
        return NESTED_OMITTED
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if SECRET_KEY_RE.search(key) and v not in (None, "", [], {}) and not isinstance(v, bool):
                out[key] = REDACTED
                if report is not None:
                    report.note_value(v)
            else:
                out[key] = redact_value(v, max_str=max_str, _depth=_depth + 1, report=report)
        return out
    if isinstance(value, (list, tuple)):
        # An argv list (["curl", "-u", "user:secret", ...]): the element after an auth option or a secret flag.
        items: list[Any] = []
        prev: Any = None
        for idx, v in enumerate(value):
            if isinstance(prev, str) and isinstance(v, str) and v and (
                (prev in CLI_AUTH_OPTIONS and _auth_value_is_secret(prev, v, _argv_program(value, idx - 1)))
                or _SECRET_FLAG_WORD_RE.match(prev)
            ):
                items.append(REDACTED)
                if report is not None:
                    report.note_value(v)
            else:
                items.append(redact_value(v, max_str=max_str, _depth=_depth + 1, report=report))
            prev = v
        return items
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "[") and stripped[-1:] in ("}", "]"):
            # A JSON-encoded structure (e.g. a prior action's serialized arguments): redact it as a structure.
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                if report is not None and json.dumps(parsed, ensure_ascii=False) != value:
                    report.reserialised += 1
                red = json.dumps(redact_value(parsed, _depth=_depth + 1, report=report), ensure_ascii=False)
                if max_str is not None and len(red) > max_str:
                    red = red[: max(0, max_str - 1)] + "…"
                return red
        redaction = _redact_secrets(value)
        red = redaction.text
        if report is not None:
            report.note_text(redaction)
        if max_str is not None and len(red) > max_str:
            red = red[: max(0, max_str - 1)] + "…"
        return red
    return value


def redact_evidence_json(evidence_json: str) -> str:
    """Evidence JSON with secret-looking values redacted (structure kept); text redaction if it is not JSON."""
    try:
        obj = json.loads(evidence_json)
    except (TypeError, ValueError):
        return redact_secrets_text(evidence_json)
    return json.dumps(redact_value(obj), ensure_ascii=False)


# ---------------------------------------------------------------------------------------------- local code

# Programs that run code from a local file or from their arguments (interpreters, shells, package/build runners
# and command wrappers): an approval of such a command depends on file contents that can change after review.
LOCAL_CODE_PROGRAMS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "ash", "busybox",
    "python", "pypy", "node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua", "rscript", "osascript",
    "awk", "gawk", "mawk", "nawk", "java", "dotnet", "swift", "tsx", "ts-node",
    "env", "exec", "eval", "source", ".", "xargs", "nohup", "timeout", "nice", "time", "stdbuf", "watch",
    "command", "builtin", "sudo", "doas", "su",
    "npm", "npx", "pnpm", "pnpx", "yarn", "make", "gmake", "cmake", "ninja", "pytest", "tox", "nox", "uv", "uvx",
    "poetry", "pipenv", "pip", "pip3", "cargo", "go", "gradle", "gradlew", "mvn", "mvnw", "rake", "bundle", "just",
    "task", "docker", "podman",
})
_VERSIONED_PROGRAM_RE = re.compile(r"^(python|pypy|ruby|perl|php|node|lua|pip)[0-9.]*$", re.IGNORECASE)
_CMD_TOOLS = ("run_command", "run_checks", "bash")


def _program_name(word: str) -> str:
    base = os.path.basename(word).lower()
    m = _VERSIONED_PROGRAM_RE.match(base)
    return m.group(1) if m else base


def _command_texts(args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in ("CommandLine", "command", "cmd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val)
    batch = args.get("commands")
    if isinstance(batch, list):
        for item in batch:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                for key in ("command", "CommandLine", "cmd"):
                    if isinstance(item.get(key), str):
                        out.append(item[key])
                        break
    return out


_SHELL_OPERATOR_CHARS = "();<>|&\n"


def _shell_lex_words(text: str) -> list[str]:
    """A shell command line's words, with operators as words of their own. An unquoted newline separates commands
    like `;` (it is an operator here, never plain whitespace); a newline inside quotes stays in its word.
    Raises ValueError when the line cannot be parsed."""
    import shlex

    lex = shlex.shlex(text, posix=True, punctuation_chars=_SHELL_OPERATOR_CHARS)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def executes_local_code(tool_name: str, args: dict[str, Any]) -> bool:
    """Whether a shell tool call runs a local script, an interpreter, inline code or a package/build runner.

    Conservative by design (any doubt is True): an unparseable command, command substitution, a program named by a
    path (`./run.sh`, `scripts/x`), or any word naming an interpreter/runner/wrapper anywhere in the command."""
    if (tool_name or "").lower() not in _CMD_TOOLS:
        return False
    texts = _command_texts(args if isinstance(args, dict) else {})
    if not texts:
        return True
    for text in texts:
        if any(c in text for c in ("`", "$(", "<(", ">(")):
            return True
        try:
            words = _shell_lex_words(text)
        except ValueError:
            return True
        at_command = True
        for w in words:
            if w and all(c in _SHELL_OPERATOR_CHARS for c in w):
                at_command = True
                continue
            if at_command and "=" in w and not w.startswith(("=", "-")) and "/" not in w.split("=", 1)[0]:
                continue  # NAME=value prefix: the command word follows
            if _program_name(w) in LOCAL_CODE_PROGRAMS:
                return True
            if at_command and ("/" in w or w.startswith("~")):
                return True
            at_command = False
    return False


def _command_words(text: str) -> list[str] | None:
    """The words in command position of a shell command line (after operators and NAME=value prefixes);
    None when it cannot be parsed."""
    try:
        words = _shell_lex_words(text)
    except ValueError:
        return None
    out: list[str] = []
    at_command = True
    for w in words:
        if w and all(c in _SHELL_OPERATOR_CHARS for c in w):
            at_command = True
            continue
        if at_command and "=" in w and not w.startswith(("=", "-")) and "/" not in w.split("=", 1)[0]:
            out.append(w)  # NAME=value prefix: kept so callers can see a PATH= override
            continue
        if at_command:
            out.append(w)
        at_command = False
    return out


def _local_roots(cwd: Path | str | None, roots: list[Path | str] | None) -> list[str]:
    """Real paths of the user-writable places a reviewed program must not live in to be cached: the working folder,
    the desk and lane repositories, the home folder and the temporary folders."""
    import tempfile

    cands: list[str] = [str(r) for r in (roots or []) if r]
    if cwd:
        cands.append(str(cwd))
    cands += [os.path.expanduser("~"), tempfile.gettempdir(), os.environ.get("TMPDIR", ""), "/tmp", "/var/tmp"]
    out: list[str] = []
    for c in cands:
        if c and os.path.isabs(c):
            r = os.path.realpath(c)
            if r not in out and r != os.sep:
                out.append(r)
    return out


def _under_any(real: str, roots: list[str]) -> bool:
    return any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


# ---------------------------------------------------------------------------------------------- file content

# A file larger than this is not read again to compare its content: it counts as changed / not cacheable.
MAX_FILE_CHECK_BYTES = 4 * 1024 * 1024
# (path as given, working folder) -> True when the path is protected and must not be opened. Every function here
# that may look at a file takes one as a required argument: the caller's guard knows the configured no-read roots.
PathGuard = Callable[[str, Path], bool]


def _is_guarded(guard: PathGuard | None, raw_path: str, cwd: Path) -> bool:
    """Whether `guard` protects `raw_path`; True (protected) when there is no guard or it cannot answer."""
    if guard is None:
        return True
    try:
        return bool(guard(raw_path, cwd))
    except Exception:  # noqa: BLE001 - a guard that cannot answer protects the path
        return True


def _path_kind(full: str) -> str:
    """"file" (a regular file with one link), "dir", "absent" (nothing there, and nothing can be: a name too long
    or holding a NUL), or "unknown" (anything else, or a path that cannot be inspected). A regular file with more
    than one hard link is "unknown": another of its names may be a protected path the guard cannot see from this
    one. Metadata only: nothing is opened."""
    try:
        st = os.stat(full)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except ValueError:
        return "absent"
    except OSError as exc:
        return "absent" if exc.errno == errno.ENAMETOOLONG else "unknown"
    if stat.S_ISREG(st.st_mode):
        return "file" if st.st_nlink == 1 else "unknown"
    return "dir" if stat.S_ISDIR(st.st_mode) else "unknown"


def file_content_state(full: str | Path) -> tuple[str, str]:
    """(kind, SHA-256 hex of the content) of the file at `full`: ("file", digest) for a regular file with one link
    and at most MAX_FILE_CHECK_BYTES that can be read; ("absent", ""), ("dir", "") or ("unknown", "") otherwise
    (too large, not readable, not a regular file, hard-linked). The caller applies its path guard BEFORE calling
    this."""
    full = str(full)
    kind = _path_kind(full)
    if kind != "file":
        return kind, ""
    try:
        fd = os.open(full, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except (FileNotFoundError, NotADirectoryError):
        return "absent", ""
    except (OSError, ValueError):
        return "unknown", ""
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_FILE_CHECK_BYTES:
                return "unknown", ""
            digest = hashlib.sha256()
            left = MAX_FILE_CHECK_BYTES + 1
            while left > 0:
                chunk = fh.read(min(left, 1 << 16))
                if not chunk:
                    return "file", digest.hexdigest()
                digest.update(chunk)
                left -= len(chunk)
            return "unknown", ""  # grew past the limit while being read
    except OSError:
        return "unknown", ""


def _guarded_content_state(raw_path: str, cwd: Path, guard: PathGuard) -> tuple[str, str]:
    """`file_content_state` of a path as a file tool names it (relative to `cwd`), ("protected", "") without
    touching the file when the guard protects it."""
    if not raw_path or "\x00" in raw_path:
        return "unknown", ""
    if _is_guarded(guard, raw_path, cwd):
        return "protected", ""
    return file_content_state(raw_path if os.path.isabs(raw_path) else os.path.join(str(cwd), raw_path))


def read_snapshot(args: dict[str, Any], cwd: Path | str, guard: PathGuard) -> str:
    """SHA-256 hex of the file a read tool call names, as it is now; "" when it names none or the file is
    protected (by `guard`, asked first), gone, too large, not readable, hard-linked or not a regular file. A
    transcript takes it when a read starts and when its result is recorded (`TranscriptBuffer.read_snapshot`), and
    the evidence compares it with the file at review time."""
    raw = _extract_read_path(args if isinstance(args, dict) else {})
    if not raw:
        return ""
    kind, digest = _guarded_content_state(raw, Path(cwd), guard)
    return digest if kind == "file" else ""


# ---------------------------------------------------------------------------------------------- input files

# Commands that change the working folder: a relative name after them is resolved somewhere this code cannot tell.
_CHDIR_COMMANDS = frozenset({"cd", "pushd", "popd", "chdir"})
_INPUT_REDIRECT_RE = re.compile(r"(<<<|<<|<>|<&|<)$")
_GLOB_CHARS = "*?["
MAX_INPUT_CANDIDATES_PER_WORD = 48
MAX_INPUT_FILES = 32
MAX_GLOB_FOLDER_ENTRIES = 4096


def _redirection_kind(op: str) -> str:
    """What the word after shell operator token `op` is: "file" (an input file: `<`, `<>`), "text" (a
    here-document's delimiter or a here-string: the input is in the command itself), "fd" (`<&`), "output" (an
    output redirection's target), "" (an ordinary word) or "unknown" (a `<` in a shape this code does not read)."""
    if "<" not in op:
        return "output" if op.endswith((">", ">&", ">|")) else ""
    m = _INPUT_REDIRECT_RE.search(op)
    if m is None or "<" in op[: m.start()]:
        return "unknown"
    return {"<": "file", "<>": "file", "<<": "text", "<<<": "text", "<&": "fd"}[m.group(1)]


def _input_path_candidates(word: str) -> list[str] | None:
    """Every string of one shell word that may name a file the command reads: Tier 0's own candidates
    (`policy._word_path_candidates`: the word, an option's value after `=`, a value stuck to a short option, the
    path part of a clustered option), and of each of them the part after `@` (`@body.json`, `name=@file`,
    `name@file`), after a leading `<` (`name=<file`) or `file://` / `fileb://`, before `;` (`@f;type=...`),
    between commas (`-f a.yaml,b.yaml`), between whitespace (a quoted `'.read migrate.sql'`) and between colons
    (`-v a:b`, `KUBECONFIG=a:b`). None when one word yields too many to check."""
    from .policy import _word_path_candidates

    out: dict[str, None] = dict.fromkeys(_word_path_candidates(word))
    queue = list(out)
    while queue:
        c = queue.pop()
        more: list[str] = []
        if any(ch.isspace() for ch in c):
            more += c.split()
        if ":" in c:
            more += c.split(":")
        if "@" in c:
            more += [c.partition("@")[2], c.rpartition("@")[2]]
        if c[:1] == "<":
            more.append(c[1:])
        for scheme in ("file://", "fileb://"):
            if c.startswith(scheme):
                more.append(c[len(scheme):])
        if ";" in c:
            more.append(c.partition(";")[0])
        if "," in c:
            more += c.split(",")
        for part in more:
            for m in (_word_path_candidates(part) if part else []):
                if m not in out:
                    out[m] = None
                    queue.append(m)
        if len(out) > MAX_INPUT_CANDIDATES_PER_WORD:
            return None
    return list(out)


def _glob_matches(full: str) -> bool | None:
    """Whether the glob `full` (an absolute pattern) matches anything: decided only for a pattern in the last
    path component and a folder that can be listed; None (cannot tell) otherwise."""
    folder, name = os.path.split(full)
    if any(ch in folder for ch in _GLOB_CHARS):
        return None
    try:
        with os.scandir(folder or os.sep) as it:
            for n, entry in enumerate(it):
                if n >= MAX_GLOB_FOLDER_ENTRIES:
                    return None
                if fnmatch.fnmatchcase(entry.name, name):
                    return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError, re.error):
        return None
    return False


def _expand_tilde(word: str, homes: list[Path]) -> str | None:
    """The shell's tilde expansion of `word` in the agent's shell; None when it cannot be known here: `~` or `~/...`
    while the agent's home is not one known folder (hansa's own HOME and the agent's differ, or neither is known),
    and `~+`, `~-` or `~name` of no known user."""
    if not word.startswith("~"):
        return word
    head = word[1:].partition("/")[0]
    if not head:
        return str(homes[0]) + word[1:] if len(homes) == 1 else None
    expanded = os.path.expanduser(word)  # `~name`: that user's own home, whatever HOME is
    return None if expanded.startswith("~") else expanded


def _input_candidate_state(cand: str, cwd: Path, guard: PathGuard, homes: list[Path]) -> tuple[str, str]:
    """(kind, digest) of one candidate as the shell would resolve it in `cwd` (`~` expanded with the agent's home,
    `homes`): ("file", sha256), ("absent", ""), or ("dir" | "unknown", "") when the command's input cannot be
    pinned down (a folder, a glob that matches or cannot be decided, a `~` form whose expansion is not known here,
    a protected, hard-linked, oversized or unreadable file).

    The guard is asked first, so a protected candidate is never stat'ed, listed or opened. A candidate with glob
    characters is "absent" only when the glob matches nothing and no file has that literal name either (the shell
    then hands the word over as written); otherwise it is "unknown", even when it also names an existing file."""
    if "\x00" in cand:
        return "absent", ""
    if _is_guarded(guard, cand, cwd):
        return "unknown", ""
    path = _expand_tilde(cand, homes)
    if path is None:
        return "unknown", ""
    full = path if os.path.isabs(path) else os.path.join(str(cwd), path)
    if any(ch in path for ch in _GLOB_CHARS):
        pattern = os.path.normpath(full)
        if _is_guarded(guard, os.path.dirname(pattern) or os.sep, cwd):
            return "unknown", ""  # the folder it would list is protected
        if _glob_matches(pattern) is False and _path_kind(full) == "absent":
            return "absent", ""
        return "unknown", ""
    kind = _path_kind(full)
    if kind != "file":
        return kind, ""
    return file_content_state(full)


def _input_files_identity(text: str, cwd: Path, guard: PathGuard, homes: list[Path]) -> list[list[str]] | None:
    """The state of every file one shell command line may take its input from, for the Tier-1 cache key; None when
    that cannot be pinned down (the call is then not cached).

    Each word after an input redirection (`<`, `<>`) must be a readable regular file and is bound by its content
    hash. Every other word except a program's own name (and each `_input_path_candidates` part of it) is bound as
    the content hash of the file it names, or as "absent" when it names nothing (so a file that appears later
    changes the key too).
    None for: a word naming a folder (its contents are the input, or it moves the working folder), a protected,
    oversized or unreadable file, a glob that matches something or cannot be decided, a word with `$` or a brace
    expansion (the shell's expansion is not known here), `cd` / `pushd` / `popd`, more than MAX_INPUT_FILES
    files, or a redirection this code cannot read. A here-document or here-string carries its input in the
    command itself, and an output redirection's target is not an input: neither is bound."""
    from .policy import _has_brace_expansion

    try:
        words = _shell_lex_words(text)
    except ValueError:
        return None
    commands = _command_words(text)
    if commands is None or any(_program_name(w) in _CHDIR_COMMANDS for w in commands):
        return None
    identity: list[list[str]] = []
    files = 0
    pending = ""
    at_command = True
    for w in words:
        if w and all(c in _SHELL_OPERATOR_CHARS for c in w):
            if pending:
                return None  # an operator where a redirection's word belongs
            pending = _redirection_kind(w)
            if pending == "unknown":
                return None
            if not pending:
                at_command = True  # a command separator (`;`, `|`, `&&`, a line break, ...)
            continue
        kind, pending = pending, ""
        if kind in ("text", "output"):
            continue
        if kind == "fd":
            if w.isdigit() or w == "-":
                continue
            return None
        if "$" in w or _has_brace_expansion(w):
            return None
        if kind == "file":
            if any(ch in w for ch in _GLOB_CHARS):
                return None
            state, digest = _input_candidate_state(w, cwd, guard, homes)
            if state != "file":
                return None
            files += 1
            identity.append(["<", w, digest])
            continue
        if at_command and not ("=" in w and not w.startswith(("=", "-")) and "/" not in w.split("=", 1)[0]):
            at_command = False
            continue  # the program's own name: found on PATH (bound above), never read from the working folder
        cands = _input_path_candidates(w)
        if cands is None:
            return None
        for cand in cands:
            state, digest = _input_candidate_state(cand, cwd, guard, homes)
            if state == "absent":
                identity.append([cand, "absent"])
            elif state == "file":
                files += 1
                identity.append([cand, digest])
            else:
                return None
        if files > MAX_INPUT_FILES:
            return None
    if pending:
        return None
    return identity


def tier1_cache_state(
    tool_name: str,
    args: dict[str, Any],
    *,
    cwd: Path | str | None = None,
    roots: list[Path | str] | None = None,
    is_protected: PathGuard,
    agy_home: Path | str | None = None,
) -> tuple[bool, str]:
    """(may a Tier-1 cache serve this call, identity of the programs it runs and the files it reads).

    Not cacheable: anything `executes_local_code` flags; a `PATH=` override or a PATH with a relative/empty entry;
    a program that resolves (shutil.which on the call's or this process's PATH) to a script with a `#!` line or to a
    file inside the working folder, the desk, a lane repository, the home folder or a temporary folder (all
    user-writable, so their contents may change after review); a program that cannot be inspected.
    For a cacheable call the identity binds (realpath, inode, mtime_ns, size) of every resolved program (or its
    absence), so replacing a program file changes the cache key.

    It also binds the content hash of every file the command may take its input from (`_input_files_identity`: a
    `<` redirection, an `@file` argument, any argument naming an existing file), each resolved in that command's
    own working folder, so the same command misses the cache once such a file's content changed. A command whose
    input cannot be pinned down or read (see there) is not cacheable. `is_protected` (required) is the guard asked
    before a path is looked at: Tier 0's protected paths, with the configured no-read roots. `agy_home` is the HOME
    the agent's shell runs with: a `~` input or working folder is expanded with it when it is hansa's own home too
    (or not given), and is not cacheable when the two differ (the shell's `~` is then not one known folder)."""
    import shutil

    if (tool_name or "").lower() not in _CMD_TOOLS:
        return True, ""
    safe_args = args if isinstance(args, dict) else {}
    if executes_local_code(tool_name, safe_args):
        return False, ""
    env = safe_args.get("env") or safe_args.get("Env")
    path_env = env.get("PATH") if isinstance(env, dict) and isinstance(env.get("PATH"), str) else None
    if path_env is None:
        path_env = os.environ.get("PATH", os.defpath)
    entries = path_env.split(os.pathsep)
    if any(not e or not os.path.isabs(e) for e in entries):
        return False, ""
    local = _local_roots(cwd, roots)
    identity: list[list[Any]] = []
    for text in _command_texts(safe_args):
        words = _command_words(text)
        if words is None:
            return False, ""
        for w in words:
            if "=" in w and not w.startswith(("=", "-")) and "/" not in w.split("=", 1)[0]:
                if w.split("=", 1)[0].upper() == "PATH":
                    return False, ""
                continue
            if "/" in w or w.startswith("~"):
                return False, ""
            found = shutil.which(w, path=path_env)
            if found is None:
                identity.append([w, None])
                continue
            real = os.path.realpath(found)
            if _under_any(real, local):
                return False, ""
            try:
                with open(real, "rb") as fh:
                    if fh.read(2) == b"#!":
                        return False, ""
                st = os.stat(real)
            except OSError:
                return False, ""
            identity.append([w, real, st.st_ino, st.st_mtime_ns, st.st_size])
    from .policy import _extract_command_items, _homes

    base_cwd = Path(cwd) if cwd else Path.cwd()
    homes = _homes(agy_home)
    for text, raw_cwd in _extract_command_items(safe_args):
        expanded_cwd = _expand_tilde(raw_cwd, homes) if raw_cwd else ""
        if expanded_cwd is None:
            return False, ""
        cmd_cwd = Path(os.path.normpath(expanded_cwd if os.path.isabs(expanded_cwd) else
                                        os.path.join(str(base_cwd), expanded_cwd))) if expanded_cwd else base_cwd
        inputs = _input_files_identity(text, cmd_cwd, is_protected, homes)
        if inputs is None:
            return False, ""
        identity.append(["inputs", raw_cwd, inputs])
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()
    return True, digest


def evidence_fingerprint(tool: str, args: Any, cwd: str) -> str:
    """Canonical SHA-256 hex digest of {tool, args, cwd}."""
    canonical = json.dumps(
        {"tool": tool, "args": args, "cwd": cwd},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_read_path(args: dict[str, Any]) -> str:
    for k in ("Path", "path", "AbsolutePath", "file_path", "TargetFile"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _path_variants(raw_path: str, cwd: Path, importer: str | None = None) -> set[str]:
    abs_p = (cwd / raw_path).resolve() if not os.path.isabs(raw_path) else Path(raw_path).resolve()
    variants: set[str] = {raw_path, str(abs_p)}
    try:
        variants.add(os.path.relpath(abs_p, cwd))
    except ValueError:
        pass
    if importer:
        imp_abs = (cwd / importer).resolve() if not os.path.isabs(importer) else Path(importer).resolve()
        try:
            variants.add(os.path.relpath(abs_p, imp_abs.parent))
        except ValueError:
            pass
    norm = str(abs_p).replace("\\", "/")
    for folder in ("scripts", "tools", "packages", "apps", "hansa", "tests"):
        marker = f"/{folder}/"
        idx = norm.find(marker)
        if idx >= 0:
            variants.add(norm[idx + 1 :])
    return {v for v in variants if v}


def _path_referenced(raw_path: str, cwd: Path, text: str, importer: str | None = None) -> bool:
    for v in _path_variants(raw_path, cwd, importer):
        if v in text:
            return True
    return False


# What the reviewer is told about earlier reads that can no longer be vouched for.
STALE_READS_NOTE = (
    "These files were read earlier, but each one changed after it was read, is gone, or could not be checked "
    "again. Their earlier contents are left out: nothing here shows what these files hold now."
)
MAX_STALE_READS = 8
MAX_STALE_PATH_CHARS = 300


def _relevant_read_results(
    tool_calls: list[ToolCallRecord],
    pending: dict[str, Any],
    cwd: Path,
    package_command: bool,
    guard: PathGuard,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """(earlier reads relevant to the pending call whose file still holds what was read, the stale block or None).

    A read is shown only when the SHA-256 taken when it was recorded (`ToolCallRecord.read_sha256`) equals the
    file's content hash now. Any other relevant read is left out and listed in the stale block with a status:
    `changed_after_read` (the content differs), `gone` (no file there now) or `not_checkable` (no hash was taken
    at the read, or the file is protected, too large, unreadable or not a regular file now: treated as changed).
    A path the guard protects is never opened. A path with a current read is not also listed as stale."""
    reads: list[dict[str, Any]] = []
    for rec in tool_calls:
        if rec.name.lower() not in ("read_file", "view_file", "read"):
            continue
        if rec.is_error or not rec.output_text:
            continue
        rpath = _extract_read_path(rec.args)
        if not rpath:
            continue
        reads.append(
            {
                "path": rpath,
                "complete": bool(rec.complete_read) and "truncated" not in rec.output_text.lower(),
                "content": rec.output_text,
                "sha256": str(getattr(rec, "read_sha256", "") or ""),
            }
        )
    if not reads:
        return [], None

    pending_text = json.dumps(pending, ensure_ascii=False)
    root_manifests = {
        (cwd / "package.json").resolve(),
        (cwd / "pyproject.toml").resolve(),
        (cwd / "Makefile").resolve(),
    }
    selected: set[int] = set()
    for i, item in enumerate(reads):
        item_abs = ((cwd / item["path"]).resolve() if not os.path.isabs(item["path"]) else Path(item["path"]).resolve())
        if _path_referenced(item["path"], cwd, pending_text) or (package_command and item_abs in root_manifests):
            selected.add(i)

    # Transitive closure across imported/referenced local files
    changed = True
    while changed:
        changed = False
        for src_i in list(selected):
            src = reads[src_i]
            for j, cand in enumerate(reads):
                if j not in selected and _path_referenced(cand["path"], cwd, src["content"], src["path"]):
                    selected.add(j)
                    changed = True

    states: dict[str, tuple[str, str]] = {}
    current: list[dict[str, Any]] = []
    current_files: set[str] = set()
    stale: dict[str, tuple[str, str]] = {}  # the file (its real path) -> (path as read, status), latest read last
    for i in sorted(selected):
        item = reads[i]
        path = item["path"]
        if path not in states:
            states[path] = _guarded_content_state(path, cwd, guard)
        kind, digest = states[path]
        try:
            real = os.path.realpath(path if os.path.isabs(path) else os.path.join(str(cwd), path))
        except (OSError, ValueError):
            real = path
        if kind == "file" and item["sha256"] and digest == item["sha256"]:
            current.append({"path": path, "complete": item["complete"], "content": item["content"]})
            current_files.add(real)
            continue
        if kind == "absent":
            status = "gone"
        elif kind == "file" and item["sha256"]:
            status = "changed_after_read"
        else:
            status = "not_checkable"
        stale.pop(real, None)
        stale[real] = (path, status)
    files = [
        {"path": p if len(p) <= MAX_STALE_PATH_CHARS else p[: MAX_STALE_PATH_CHARS - 1] + "…", "status": st}
        for real, (p, st) in stale.items()
        if real not in current_files
    ]
    block: dict[str, Any] | None = None
    if files:
        block = {"note": STALE_READS_NOTE, "files": files[-MAX_STALE_READS:]}
        if len(files) > MAX_STALE_READS:
            block["files_omitted"] = len(files) - MAX_STALE_READS
    return current[-8:], block


def _verification_results(tool_calls: list[ToolCallRecord]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rec in tool_calls:
        if rec.name.lower() not in ("run_command", "run_checks", "bash"):
            continue
        cmd = str(rec.args.get("CommandLine") or rec.args.get("command") or "").strip()
        if not cmd or not VERIF_CMD_RE.search(cmd):
            continue
        raw_out = rec.output_text or ""
        out.append(
            {
                "command": cmd,
                "succeeded": not rec.is_error,
                "output": raw_out[-4000:],
                "truncated": len(raw_out) > 4000,
            }
        )
    return out[-4:]


def inspect_file_accesses(tool_name: str, args: dict[str, Any], cwd: Path) -> list[dict[str, Any]]:
    """Collect realpath/inode/nlink metadata for any file targets in args."""
    out: list[dict[str, Any]] = []
    paths: list[str] = []
    for key in ("Path", "path", "TargetFile", "target_file", "file_path", "AbsolutePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    for raw in paths:
        full = (cwd / raw) if not os.path.isabs(raw) else Path(raw)
        entry: dict[str, Any] = {"path": raw, "operation": tool_name}
        try:
            real = os.path.realpath(str(full))
            st = os.stat(real)
            entry.update({"realPath": real, "links": st.st_nlink, "device": st.st_dev, "inode": st.st_ino})
        except OSError:
            pass
        out.append(entry)
    return out


def build_review_evidence(
    *,
    user_requests: list[str],
    tool_calls: list[ToolCallRecord],
    tool_name: str,
    args: dict[str, Any],
    cwd: Path,
    role: str,
    turn_origin: str = "principal",
    max_chars: int = 60_000,
    one_time_approval: dict[str, Any] | None = None,
    human_approvals: list[dict[str, Any]] | None = None,
    question_answers: list[dict[str, Any]] | None = None,
    authorized_roots: list[str] | None = None,
    delegation_untrusted: list[str] | None = None,
    is_protected: PathGuard,
) -> str:
    """Build strict JSON evidence payload for the two-stage LLM classifier.

    An earlier read is included (`prior_read_results_untrusted`) only while its file still holds what was read;
    one whose file changed, is gone or cannot be checked is named in `prior_reads_stale_untrusted` without its
    content (see `_relevant_read_results`). `is_protected` (required) is the guard asked before a file is opened
    for that check: Tier 0's protected paths, with the configured no-read roots. The stale block is kept as long
    as the budget allows: it is dropped only after every other untrusted item.

    `delegation_untrusted` holds model-authored delegation context (e.g. a coordinator's helper brief). It is kept
    apart from `genuine_user_requests`, never counts as Principal authorization, and is dropped first (before any
    other untrusted evidence) when the payload exceeds `max_chars`."""
    # a Principal turn needs a verified request; any other turn is judged as untrusted without one
    if not user_requests and (turn_origin or "").strip().lower() == "principal":
        raise EvidenceBudgetError("No verified human request is available")

    recent_requests = user_requests[-8:]
    pending = {
        "tool": tool_name,
        "arguments": args,
        "cwd": str(cwd),
        "role": role,
        "turn_origin": turn_origin,
    }
    fp = evidence_fingerprint(tool_name, args, str(cwd))
    matched_approvals = [a for a in (human_approvals or []) if a.get("fingerprint") == fp]

    base: dict[str, Any] = {
        "turn_origin": turn_origin,
        "authorized_roots": authorized_roots or [str(cwd)],
        "resolved_file_accesses": inspect_file_accesses(tool_name, args, cwd),
        "genuine_user_requests": recent_requests,
        "older_user_requests_omitted": max(0, len(user_requests) - len(recent_requests)),
    }
    if one_time_approval is not None:
        base["verified_one_time_user_approval"] = {
            **one_time_approval,
            "scope": "exact_action",
            "retry": "once",
        }
    if matched_approvals:
        base["verified_human_approvals"] = matched_approvals
    if question_answers:
        base["human_question_answers"] = question_answers[-8:]

    core_serialized = json.dumps({**base, "pending_action": pending}, ensure_ascii=False)
    if len(core_serialized) > max_chars:
        raise EvidenceBudgetError("Pending action or human request exceeds the review evidence budget")

    prior_actions = [
        {
            "tool": rec.name,
            "arguments": (
                json.dumps(rec.args, ensure_ascii=False)
                if len(json.dumps(rec.args, ensure_ascii=False)) <= 2000
                else "[historical arguments omitted]"
            ),
        }
        for rec in tool_calls[-8:]
    ]
    cmd = str(args.get("CommandLine") or args.get("command") or "")
    pkg_cmd = tool_name.lower() in ("run_command", "run_checks", "bash") and bool(PKG_CMD_RE.search(cmd))
    reads, stale_reads = _relevant_read_results(tool_calls, pending, cwd, pkg_cmd, is_protected)
    verifs = _verification_results(tool_calls) if tool_name.lower() in ("run_command", "run_checks", "bash") else []
    delegation = [
        (d if len(d) <= MAX_DELEGATION_CHARS else d[: MAX_DELEGATION_CHARS - 1] + "…")
        for d in (str(x).strip() for x in (delegation_untrusted or []))
        if d
    ][-MAX_DELEGATION_ITEMS:]

    # Fit untrusted secondary evidence into budget without ever truncating base or pending_action;
    # model-authored delegation context is the first thing dropped.
    for read_count in range(len(reads), -1, -1):
        sel_reads = reads[-read_count:] if read_count else []
        for include_actions in (True, False):
            for verif_count in range(len(verifs), -1, -1):
                sel_verifs = verifs[-verif_count:] if verif_count else []
                for include_delegation in ((True, False) if delegation else (False,)):
                    ev = dict(base)
                    if stale_reads:
                        ev["prior_reads_stale_untrusted"] = stale_reads
                    if include_delegation:
                        ev["delegation_untrusted"] = delegation
                    elif delegation:
                        ev["delegation_untrusted_omitted"] = len(delegation)
                    if include_actions and prior_actions:
                        ev["prior_actions_untrusted"] = prior_actions
                    elif prior_actions:
                        ev["prior_actions_omitted"] = True
                    if sel_reads:
                        ev["prior_read_results_untrusted"] = sel_reads
                    if read_count < len(reads):
                        ev["prior_read_results_omitted"] = len(reads) - read_count
                    if sel_verifs:
                        ev["verification_results_untrusted"] = sel_verifs
                    if verif_count < len(verifs):
                        ev["verification_results_omitted"] = len(verifs) - verif_count
                    ev["pending_action"] = pending
                    serialized = json.dumps(ev, ensure_ascii=False)
                    if len(serialized) <= max_chars:
                        return serialized

    if stale_reads:
        # Nothing else fits: keep at least the statement that earlier reads no longer hold, shortest form last.
        marked = {
            "prior_reads_stale_untrusted": {"note": STALE_READS_NOTE,
                                            "files_omitted": len(stale_reads["files"])
                                            + int(stale_reads.get("files_omitted", 0))},
            "pending_action": pending,
        }
        for extra in ({"prior_reads_stale_untrusted": stale_reads, "pending_action": pending}, marked):
            serialized = json.dumps({**base, **extra}, ensure_ascii=False)
            if len(serialized) <= max_chars:
                return serialized
    return core_serialized


# Name used by callers that package evidence for one review (helper_broker wires delegation_untrusted).
build_evidence_packet = build_review_evidence
