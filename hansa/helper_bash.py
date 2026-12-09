"""The read-only helpers' (scout, reviewer) PreToolUse hook on Bash: a command that only reads goes on to Claude Code's
usual permission check; any other is blocked (exit 2, with the reason on stderr). A word the shell rewrites before
the program runs -- a pattern outside quotes in a find or hansa command, a brace expansion outside quotes anywhere --
is refused too: the rule judges the words as they are written and cannot know what the program would get. Claude
Code runs it only while that helper is active (the hooks field of its definition, hansa/agents/*.md). Run as a file,
with no hansa import, so it starts fast and reads nothing of the desk: python3 -I hansa/helper_bash.py, its input
Claude Code's hook JSON."""
from __future__ import annotations

import json
import shlex
import sys

# programs that only read, as a helper runs them (find without its actions that run or write, below)
READERS = {"grep", "find", "ls", "cat", "head", "tail", "wc", "stat", "pwd"}
FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
# A shell rewrites a word that holds a pattern (`*?[`, and `#`/`^`, which zsh's extendedglob reads as patterns) or a
# brace expansion before the program runs. These decide whether it would; quoting and a backslash stop it
GLOB_CHARS = set("*?[#^")
# hansa's commands that read: the words after hansa, each alone or with what may follow it
HANSA_READERS = {"show", "diff", "git", "status", "explain", "help", "decisions", "changelog", "cost"}


def _outside_quotes(command: str):
    """The command's characters as bash and zsh read them outside quotes: (index, character), escapes left out."""
    i, end, quote = 0, len(command), ""
    while i < end:
        c = command[i]
        if quote == "'":  # a backslash is ordinary there, and only ' closes
            if c == "'":
                quote = ""
            i += 1
        elif quote == '"':  # only " closes, and a backslash escapes just " and \
            if c == "\\" and i + 1 < end and command[i + 1] in '"\\':
                i += 2
            else:
                if c == '"':
                    quote = ""
                i += 1
        elif c == "\\":
            i += 2
        elif c in "'\"":
            quote = c
            i += 1
        else:
            yield i, c
            i += 1


def _shell_would_rewrite(program: str, command: str) -> str:
    """Why the shell rewrites a word of this command before it runs, '' when it leaves every word as written."""
    outside = list(_outside_quotes(command))
    if program in ("find", "hansa") and any(c in GLOB_CHARS for _i, c in outside):
        return "a pattern outside quotes is expanded by the shell; quote the pattern or name the files"
    opens = []
    for position, (_i, c) in enumerate(outside):
        if c == "{":
            opens.append(position)
        elif c == "}" and opens:
            start = opens.pop()
            between = "".join(ch for _j, ch in outside[start + 1:position])
            if "," in between or ".." in between:  # {a,b} and {1..3} expand; {} and {a} do not
                return "a brace expansion outside quotes is expanded by the shell; quote it or escape the braces"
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
        return _shell_would_rewrite(first, command)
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
    return _shell_would_rewrite("hansa", command)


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
