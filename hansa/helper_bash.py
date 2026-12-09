"""The read-only helpers' (scout, reviewer) PreToolUse hook on Bash: a command that only reads goes on to Claude Code's
usual permission check; any other is blocked (exit 2, with the reason on stderr). The words of a find or hansa
command decide whether it only reads, so the shell must hand them on as they are written: there, outside quotes only
plain characters may stand, and everything else goes inside single quotes. Claude Code runs it only while that helper
is active (the hooks field of its definition, hansa/agents/*.md). Run as a file, with no hansa import, so it starts
fast and reads nothing of the desk: python3 -I hansa/helper_bash.py, its input Claude Code's hook JSON."""
from __future__ import annotations

import json
import shlex
import sys

# programs that only read, as a helper runs them (find without its actions that run or write, below)
READERS = {"grep", "find", "ls", "cat", "head", "tail", "wc", "stat", "pwd"}
FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
# What may stand outside quotes in a find or hansa command, whose words the rule judges: no shell makes a pattern, a
# brace expansion or an escape of these, so the rule needs no list of what a shell expands. (A `~` or, in zsh, a `=`
# that starts a word may become a path, which is no find action and no hansa command.)
PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 \t_@%+=:,./~-")
# hansa's commands that read: the words after hansa, each alone or with what may follow it
HANSA_READERS = {"show", "diff", "git", "status", "explain", "help", "decisions", "changelog", "cost"}


def _not_as_written(program: str, command: str) -> str:
    """Why the shell might not hand this find or hansa command's words on as they are written, '' when it does."""
    quote, remedy = "", "put that word in single quotes"
    for c in command:
        if quote == "'":  # anything may stand there: only ' closes, and a backslash is ordinary
            if c == "'":
                quote = ""
        elif c == "\\":  # outside quotes it escapes, inside "..." it escapes some characters and not others
            return f"in a {program} command a backslash may stand only inside single quotes; {remedy}"
        elif quote == '"':  # `$` and the backtick are refused in every command, so the rest is as written
            if c == '"':
                quote = ""
        elif c in "'\"":
            quote = c
        elif c not in PLAIN:
            return f"in a {program} command {c!a} may not stand outside quotes; {remedy}"
    return ""


def refusal(command: str) -> str:
    """Why a helper may not run this command, '' when it only reads."""
    if not isinstance(command, str) or not command.strip():
        return "no command"
    if "\0" in command:
        return "it holds a NUL byte, which hides the end of the command"
    if any(c in command for c in "$`\n\r"):
        return "it expands or runs more than one command"
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    # `#` starts no comment: bash and zsh take it as one only at the start of a word, shlex anywhere. Treated as
    # any other character, a `#` cannot hide a second command or a redirection behind it.
    lex.commenters = ""
    try:
        words = list(lex)
    except ValueError:
        return "it cannot be read as one command"
    if any(w and all(c in "();<>|&" for c in w) for w in words):
        return "it runs more than one command or redirects one"
    first, rest = words[0], words[1:]
    if first in READERS:
        if first == "find" and FIND_ACTIONS & set(rest):
            return "find runs or writes there"
        return _not_as_written(first, command) if first == "find" else ""
    if first != "hansa":
        return f"{first} is not one of the reading commands"
    if not rest or rest[0].startswith("-"):
        return "hansa's options go after its command"
    cmd, after = rest[0], rest[1:]
    reading = (cmd in HANSA_READERS or cmd == "desks" and after in ([], ["--json"])  # desks lists; --forget changes
               or cmd == "goal" and after and after[0] in ("list", "show")
               or cmd == "lane" and not after  # lane alone lists; every subcommand changes something
               or cmd == "gaps" and (not after or after == ["--all"] or (len(after) == 2 and after[0] == "show"))
               # notes lists; archive moves a section and --to picks its other file, wherever the word stands (also after --)
               or cmd == "notes" and not any(w.startswith("-") or w == "archive" for w in after))
    if not reading:
        return f"hansa {cmd} {' '.join(after[:1])}".strip() + " changes something or is not a reading command"
    return _not_as_written("hansa", command)


def main() -> int:
    try:
        given = json.loads(sys.stdin.read(1 << 20) or "{}")
        command = ((given.get("tool_input") or {}).get("command") if isinstance(given, dict) else None) or ""
    except (ValueError, AttributeError):
        command = ""
    why = refusal(command)
    if not why:
        return 0
    print(f"hansa: this helper only reads, so it runs reading commands only ({why}); ask the coordinator to have "
          "it done", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
