"""Prepare worktrees, guard Git state, stage and commit work, and inspect changes for landing."""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import functools
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from . import account, project_files, without_session
from .desk import (Desk, HANSA_IDENTITY, copy_file, identity_problem, parse_identity, read_json, resolved,
                   update_message, write_json, write_text)

# Given to every git status and diff of hansa's that reads a worktree's files: git never looks into a repository
# there (a submodule, or one a worker made), where git would run git under that repository's own config.
NO_SUBMODULES = "--ignore-submodules=all"


def checkout_git_settings(hooks: str = "") -> list:
    """What hansa runs every git command of its own with, in a worktree and in the lane's own checkout alike, whatever
    a setting there (or a file it includes) says: no fsmonitor (a command git runs at status, diff and add), hooks
    from an empty folder (a merge's pre-merge-commit and post-merge, a checkout's post-checkout, a commit's hooks,
    reference-transaction, pre-auto-gc and every other: given on the command line, this also holds for the git that
    git itself starts), and no signing program for its commits and tags. What a principal's hook did at a merge
    belongs in the lane's setup or a release target's command. hooks: the empty folder, when not this process's
    (no_hooks)."""
    return ["-c", "core.fsmonitor=false", "-c", f"core.hooksPath={hooks or no_hooks()}",
            "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false"]


def worktree_git_settings(hooks: str = "") -> list:
    """What hansa runs git with in a linked worktree: checkout_git_settings, and git never goes into a submodule."""
    return [*checkout_git_settings(hooks),
            # nor into a submodule: what hansa's status, diff and add scan there is stopped where they run them
            # (NO_SUBMODULES, add_all), and what checks it out or updates it is stopped here
            "-c", "submodule.recurse=false", "-c", "diff.ignoreSubmodules=all", "-c", "status.submoduleSummary=false",
            "-c", "diff.submodule=short"]


GIT_ID = {"GIT_AUTHOR_NAME": "hansa", "GIT_AUTHOR_EMAIL": "hansa@localhost",
          "GIT_COMMITTER_NAME": "hansa", "GIT_COMMITTER_EMAIL": "hansa@localhost"}

# What no worker command may write in git's own folders, so history stays hansa's whatever runs git
# (git -c k=v commit, a build script): in the repository's common folder, and in the worktree's own.
# Claude Code opens the whole common folder for writing, so the sandbox also keeps every other entry in it
# (git_write_deny): of the common folder only the worktree's own folder under worktrees/ is left, not
# another worktree's folder (its commondir or gitdir would lead hansa's git there to hooks of a worker's making).
GIT_COMMON_DENY = ("objects", "refs", "packed-refs", "HEAD", "config", "hooks", "info", "logs", "config.worktree")
# config.worktree: with extensions.worktreeConfig on (git sparse-checkout sets it), git takes settings from it,
# core.fsmonitor among them, which runs a command at the next git status there, hansa's own outside the sandbox
# What says a merge, cherry-pick, revert or rebase is under way in a worktree's own folder: git commit takes a
# MERGE_HEAD there as a second parent, so one a worker wrote would put a commit nobody reviewed into the history
# of hansa's commit. Workers and verifiers never merge (hansa does), so they may not write them. hansa makes none of them when missing (an empty MERGE_HEAD says a merge is under way), so on Linux, where
# the sandbox keeps only what is there when a command starts, the check before hansa commits (check_no_operation)
# is what holds.
GIT_OPS = ("MERGE_HEAD", "MERGE_MODE", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")
GIT_OWN_DENY = ("HEAD", "logs", "commondir", "gitdir", "config.worktree", *GIT_OPS)
GIT_DENY_DIRS = ("objects", "refs", "hooks", "info", "logs")  # the folders among them; the rest are files
# What hansa clears from a worktree's own folder once it has committed there: what was left of a merge it made the
# commit of (commit_work)
GIT_MERGE_LEFT = ("MERGE_HEAD", "MERGE_MODE", "MERGE_MSG", "AUTO_MERGE")
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The characters a deny pattern keeps in a [...] class (others_than, as ranges: name_classes), with -: those of the names hansa and
# git give branches, worktrees' folders and git's own files. A name made later with another character is not
# kept by the patterns (one there when the run starts is, by name), and hansa never uses one. macOS's sandbox
# matches paths without regard to case, so a letter is left out of a class in both cases, it reads a - just
# before ] as a range up to the end of the character set, so - goes first, and it drops a class of more than
# CLASS_MAX elements, so a long one is split (name_classes). hansa's own names are small letters, digits, . _
# and -: on a case-insensitive volume a capital is the same name, and on a case-sensitive one a name with a
# capital is kept only when it is there as a run starts, as one with another character is.
NAME_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._"
# The most elements (a character, \. among them, a leading - too, or a range) a [...] class may hold in macOS's
# sandbox, as measured with srt: with 15 a class keeps each of its characters wherever it stands; with 16 the
# whole class matches nothing, silently, and the profile still applies ([c + 15 more]* kept neither cx nor 0x).
# name_classes splits a longer class into patterns of at most this many, which act together.
CLASS_MAX = 15
# What a worker's sandbox on Linux (bubblewrap, in Claude Code and srt alike) mounts an empty file over at the top
# of the worktree when it is missing, so it cannot be made: its fixed list of files a program may run or obey
# (.gitconfig to .mcp.json) and the folders .vscode and .idea. It removes them once no sandbox of its run is
# still up; while one is, git in the sandbox does not list them (LINUX_PRELUDE). Under .claude/ it does the same
# for the settings, skills, hooks and the like it protects there, which git in the sandbox still lists. The macOS sandbox (Seatbelt) makes none; Claude Code's own
# .claude/.cc-writes there is an empty folder, which git does not list. sandbox_leftovers keeps them all out.
SANDBOX_PLACEHOLDERS = (".gitconfig", ".gitmodules", ".bashrc", ".bash_profile", ".zshrc", ".zprofile", ".profile",
                        ".ripgreprc", ".mcp.json", ".vscode", ".idea")
# sandbox-runtime's fixed protected files and folders, plus all of .claude: Claude Code protects settings,
# commands, agents, skills and hooks there, and its exact list changes between versions. Match from the
# repository's top, without regard to case and by whole path segments, when committing the index.
SANDBOX_PROTECTED_PATHS = (*SANDBOX_PLACEHOLDERS, ".claude")
# Project settings may run commands when opened. Refuse worker changes to these names at any depth,
# including on Linux where the sandbox can only protect fixed paths. Keep while workers can change them.
PROJECT_SETTINGS_NAMES = (".claude", ".codex", ".agents")


class LaneCannotStart(RuntimeError):
    """A task could not start for a reason of the machine or of its lane, not its own: it goes back to the queue,
    no try used, and the lane waits (start_hold) until the cause is gone (start_cause_holds). cause: "claude"
    (no claude to run: every lane that takes work waits), "repo" (the lane's repository folder is not there),
    "worktree" (git cannot prepare the lane's worktree). str(): the whole reason."""

    def __init__(self, why: str, cause: str) -> None:
        self.cause = cause
        super().__init__(why)


# what git_folders found within one start (git_folders_kept), by _git_folders_key; None outside one
_GIT_FOLDERS: contextvars.ContextVar = contextvars.ContextVar("git_folders", default=None)


def git_folders_kept(fn):
    """`fn`, one start of a run (worker, verifier, setup and check, merge check, lane try): it builds
    the sandbox several times, and each build asks git_folders several times for the same two folders, so they
    are worked out once there. The .git file is still checked before each git command (check_git_file)."""
    @functools.wraps(fn)
    def kept(*args, **kwargs):
        if _GIT_FOLDERS.get() is not None:  # within a start already
            return fn(*args, **kwargs)
        token = _GIT_FOLDERS.set({})
        try:
            return fn(*args, **kwargs)
        finally:
            _GIT_FOLDERS.reset(token)
    return kept


_NO_HOOKS = []  # the empty folder hansa's git in a worktree takes its hooks from, made once (no_hooks)
NO_HOOKS_PREFIX = "hansa-no-hooks-"
TMP_SWEEP_AGE = 3600  # seconds: an empty folder of hansa's this old in the temporary folder is a leftover (sweep_tmp)


def no_hooks() -> str:
    """Made once a process, and removed as it exits (_remove_no_hooks); one a process left (it exec'd another
    program, or was killed) is swept later (sweep_tmp)."""
    if not _NO_HOOKS:
        _NO_HOOKS.append(tempfile.mkdtemp(prefix=NO_HOOKS_PREFIX))  # 0700, the desk's account's alone
        atexit.register(_remove_no_hooks)
    if not os.path.isdir(_NO_HOOKS[0]):  # removed meanwhile (a /tmp cleaner): a new one
        _NO_HOOKS[0] = tempfile.mkdtemp(prefix=NO_HOOKS_PREFIX)
    return _NO_HOOKS[0]


def _remove_no_hooks() -> None:
    if _NO_HOOKS:
        with contextlib.suppress(OSError):
            os.rmdir(_NO_HOOKS[0])  # empty, as git never writes there; one that is not stays


def sweep_tmp(*bases: str) -> list:
    """Empty folders hansa made in the temporary folders (bases: tempfile's and /tmp) that a process left, older than
    TMP_SWEEP_AGE and this account's: the hansa-no-hooks-* of a process that exec'd another program or was killed
    (no_hooks), and the hansa-<uid> of session inboxes no session uses now (notify.socket_path). Only empty ones
    are removed, so a folder in use stays. hansa serve sweeps as it starts and each hour. Returns what it removed."""
    gone, mine = [], f"hansa-{os.getuid()}"
    for base, n in [(b, n) for b in dict.fromkeys(bases or (tempfile.gettempdir(), "/tmp")) for n in _names(b)]:
        if not (n.startswith(NO_HOOKS_PREFIX) or n == mine):
            continue
        f = os.path.join(base, n)
        try:
            st = os.lstat(f)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or time.time() - st.st_mtime < TMP_SWEEP_AGE \
                    or (_NO_HOOKS and f == _NO_HOOKS[0]):
                continue
            os.rmdir(f)
            gone.append(f)
        except OSError:  # not empty, or another's: left as it is
            continue
    return gone


def _names(d: str) -> list:
    try:
        return os.listdir(d)
    except OSError:
        return []


# Review shows Git's own patch and gitlink commit IDs. An inline submodule diff can run a
# program configured in that repository, and checking its dirty files also enters it.
GIT_REVIEW_CONFIG = ("-c", "diff.submodule=short", "-c", "submodule.recurse=false",
                     "-c", "diff.ignoreSubmodules=dirty", "-c", "status.submoduleSummary=false")
GIT_REVIEW_NO_PROGRAMS = ("--no-ext-diff", "--no-textconv")
GIT_REVIEW_DIFF = (*GIT_REVIEW_NO_PROGRAMS, "--ignore-submodules=dirty")


def is_linked(cwd) -> bool:
    """Whether cwd is the top of a linked worktree (its .git a file)."""
    return os.path.isfile(os.path.join(str(cwd), ".git")) and not os.path.islink(os.path.join(str(cwd), ".git"))


def git_settings(cwd) -> list:
    """The settings hansa's own git runs with in cwd: a linked worktree's, else those of the lane's own checkout."""
    return worktree_git_settings() if is_linked(cwd) else checkout_git_settings()


def git(*args, cwd, env=None, stdin=None, raw=False) -> str:
    """git's output, as text; raw: its bytes, stdin given as bytes."""
    check_main_checkout(cwd)  # a linked worktree's git folder is checked with its .git file (check_git_file)
    # Hansa reads git's diagnostics and --shortstat in English, even with a caller's locale override.
    # Keep this in the child environment: workers and lane commands retain their own locale.
    e = {**without_session(os.environ), **GIT_ID, **(env or {}), "LC_ALL": "C"}
    r = subprocess.run(["git", "-c", "core.quotePath=false", *git_settings(cwd), *args],
                       cwd=str(cwd), env=e, capture_output=True, input=stdin,
                       **({} if raw else {"text": True, "errors": "replace"}))
    if raw:
        if r.returncode:
            r.stderr = r.stderr.decode("utf-8", "replace")
        else:
            return r.stdout
    if r.returncode:
        refused = account.git_refusal(r.stderr or "", cwd)
        if refused:
            raise RuntimeError(refused)
        said, head = (r.stderr or r.stdout).strip(), f"git {' '.join(args[:2])} failed: "
        e = RuntimeError(head + said[:300])  # short where it is printed; a task's git_error keeps more (finish)
        e.said = head + said[:600]
        raise e
    # NUL-delimited names may start or end in whitespace; only scalar/human output is stripped.
    return r.stdout if "-z" in args else r.stdout.strip()


def repo_identity(repo) -> tuple:
    """(user.name, user.email, why not) as the repository's own config sets them: '' for each it does not or that git
    could not write, and for each of those it sets, why it is not usable. Read from its local config alone (git
    config --local, nothing it includes, no global or system config), never the account's own identity."""
    out, bad = [], []
    for key in ("user.name", "user.email"):
        try:
            v = git("config", "--local", "--no-includes", "--get", key, cwd=repo,
                    env={"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        except (RuntimeError, OSError):
            v = ""
        why = identity_problem(f"{v} <x>" if key == "user.name" else f"x <{v}>") if v else ""
        if why:
            # the problem of the whole Name <email> form, said of the one part
            why = why.replace(" inside the name or the email: Name <email>", "").replace(": Name <email>", "")
            bad.append(f"its {key} {json.dumps(v[:80], ensure_ascii=False)} is not usable: it {why}")
        out.append("" if why else v)
    return (*out, "; ".join(bad))


def lane_identity(lane) -> tuple:
    """(name, email, where it comes from) of the author and committer of the commits hansa makes for a lane: the
    lane's identity, else the repository's own user.name and user.email (each hansa's own where it sets only the
    other, or sets one git could not write), else hansa's own."""
    lane = lane or {}
    own = parse_identity(lane.get("identity"))
    if own:
        return (*own, "the lane's identity")
    name, email, bad = repo_identity(lane["repo"]) if lane.get("repo") else ("", "", "")
    bad = f" ({bad})" if bad else ""
    if name or email:
        missing = "name" if not name else "email" if not email else ""
        return (name or HANSA_IDENTITY[0], email or HANSA_IDENTITY[1],
                "the repository's own config (git config --local user.name and user.email)"
                + (f"; hansa's own {missing} for what it {'cannot use' if bad else 'leaves out'}{bad}"
                   if missing else ""))
    if bad:
        return (*HANSA_IDENTITY, f"hansa's own: the lane sets none and the repository's config sets none that is "
                                 f"usable{bad}")
    return (*HANSA_IDENTITY, "hansa's own: neither the lane nor the repository's config sets one")


def identity_env(lane) -> dict:
    """lane_identity as git's author and committer variables, for a command that writes a commit."""
    name, email, _ = lane_identity(lane)
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def full_paths(paths) -> list:
    """Each path as given and with links resolved (/tmp is /private/tmp on macOS), once; as given only where
    its links cannot be followed."""
    return list(dict.fromkeys(str(x) for q in paths for x in (Path(q), Path(resolved(str(q)) or q))))


def git_write_deny(wt: Path) -> list:
    """The paths in git's folders for the worktree `wt` that a sandboxed worker may not write, worked
    out now: Claude Code opens a linked worktree's shared git folder for writing. The worktree's own
    .git file is among them: pointed at a git folder of the worker's making, it would run the worker's
    hooks and settings the next time hansa runs git there, outside the sandbox. Then patterns
    (others_than) for what is made in those folders later, while the run lasts."""
    dot = [Path(wt) / ".git"]
    kept = full_paths([*_git_folder_deny(wt), *_git_others(wt), *dot])
    return kept + [p for p in _git_patterns(wt) if p not in kept]


def git_folders(wt: Path) -> tuple:
    """(the repository's common git folder, the worktree's own). A main checkout has no folder of its own
    (and no commondir or gitdir): its folder is the common one. Within one start (git_folders_kept) asked of
    git once for each state of the worktree's .git and the commondir it leads to (_git_folders_key)."""
    kept = _GIT_FOLDERS.get()
    key = _git_folders_key(wt) if kept is not None else None
    if key is not None and key in kept:
        return kept[key]
    common = Path(wt) / git("rev-parse", "--git-common-dir", cwd=wt)  # relative to wt, or absolute
    out = common, Path(git("rev-parse", "--absolute-git-dir", cwd=wt))
    if key is not None and key == _git_folders_key(wt):  # not changed while git was asked
        kept[key] = out
    return out


def _git_folders_key(wt: Path):
    """What git's answer to git_folders rests on, read as plain files and never through git: the worktree's path,
    its .git (a file's bytes, a folder's identity) and the commondir of the git folder it leads to. None when
    one cannot be read: then git is asked."""
    wt = Path(wt).absolute()
    dot = wt / ".git"
    try:
        st = os.lstat(dot)
        if stat.S_ISREG(st.st_mode):
            with os.fdopen(os.open(dot, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as fh:
                held = fh.read(4097)
            text = held.decode("utf-8", "replace").strip()
            admin = Path(text[len("gitdir:"):].strip()) if text.startswith("gitdir:") else None
            admin = wt / admin if admin is not None and not admin.is_absolute() else admin
        elif stat.S_ISDIR(st.st_mode):
            held, admin = ("folder", st.st_dev, st.st_ino), dot
        else:
            return None
        common = admin / "commondir" if admin is not None else None
        there = common.read_bytes() if common is not None and common.is_file() else b""
    except OSError:
        return None
    return str(wt), held, there


def _git_folder_deny(wt: Path) -> list:
    """The named paths of git_write_deny in git's folders: the repository's common folder and the worktree's
    own. make_git_write_deny makes the missing ones."""
    common, own = git_folders(wt)
    linked = own.resolve() != common.resolve()
    in_common, in_own = GIT_COMMON_DENY, GIT_OWN_DENY
    # GIT_OPS on Linux only when there:
    # the sandbox there would put a device where one is missing, and git would take that for a merge under way
    return [*(common / f for f in in_common),
            *(own / f for f in in_own if linked and not (account.LINUX and f in GIT_OPS and not os.path.lexists(own / f)))]


def _git_open(wt: Path) -> list:
    """What of the common folder git_write_deny does not keep whole, as (folder, the names in it left open):
    the worktree's own folder under worktrees/."""
    common, own = git_folders(wt)
    if own.resolve() == common.resolve():
        return []
    out = [(common, ("worktrees",)), (common / "worktrees", (own.name,))]
    return out


def _git_others(wt: Path) -> list:
    """Every entry there is now in a folder of _git_open but the names left open: other worktrees' folders,
    other refs and tags, other branches' logs, and what else git keeps in the common folder."""
    out = []
    for folder, names in _git_open(wt):
        try:
            out += [folder / n for n in sorted(os.listdir(folder)) if n not in names]
        except OSError:  # not there (no tags yet, say): nothing in it to keep
            pass
    return out


def others_than(folder: Path, names) -> list:
    """Patterns (globs, as the sandbox reads them) for each name in `folder` but `names`, made there now or
    later: for each start of one of `names`, a name going on with another character (NAME_CHARS) and, when
    it is not one of them, that start itself. None when a name has a character outside NAME_CHARS and -."""
    if any(c not in NAME_CHARS + "-" for n in names for c in n):
        return []
    out = []

    def walk(start, rest):
        nexts = sorted({s[0] for s in rest if s})
        out.extend(f"{folder}/{start}[{c}]*" for c in name_classes(nexts))
        if start and "" not in rest:
            out.append(f"{folder}/{start}")
        for c in nexts:
            walk(start + c, [s[1:] for s in rest if s and s[0] == c])
    walk("", list(names))
    return out


def name_classes(left_out) -> list:
    """What goes between [ and ] for the characters of NAME_CHARS and - but `left_out`, as macOS's sandbox reads
    a class: - first when kept, then digits, capitals and small letters each as runs (0-9A-Za-np-z), then . and _;
    one class, or several of at most CLASS_MAX elements each, which together hold them all: then the small letters
    go in one of their own (for o, r, l and w: -0-9A-KMNPQS-VX-Z._ and a-kmnpqs-vx-z), each its own pattern.
    Three facts of that reading shape it. It matches paths without regard to case, so [A] holds a and [B-Z] holds
    c: a letter left out is left out in both cases (for ("a",): -0-9B-Zb-z._). A - just before ] is a range up
    to the end of the character set ([_-] holds every small letter), while a - first is a plain -. And a class
    of more than CLASS_MAX elements matches nothing. macOS also refuses a sandbox whose profile holds two or more
    classes listing some sixty characters one by one; ranges it takes. A negated class cannot stand in: srt
    escapes ^ (so [^w] holds ^ and w), and [!w] holds ! and w."""
    gone = {c.lower() for c in left_out} | {c.upper() for c in left_out}

    def runs(group):  # the elements of a class for the characters of `group` it keeps
        kept, out, i = [c in NAME_CHARS + "-" and c not in gone for c in group], [], 0
        while i < len(group):
            if not kept[i]:
                i += 1
                continue
            j = i
            while j + 1 < len(group) and kept[j + 1]:
                j += 1
            out += [group[i]] if i == j else [group[i], group[j]] if j == i + 1 else [f"{group[i]}-{group[j]}"]
            i = j + 1
        return out
    dash, digits, capitals, small = runs("-"), runs("0123456789"), runs("ABCDEFGHIJKLMNOPQRSTUVWXYZ"), runs("abcdefghijklmnopqrstuvwxyz")
    rest = [c for c in "._" if c in NAME_CHARS and c not in gone]
    if len(dash + digits + capitals + small + rest) <= CLASS_MAX:
        return ["".join(dash + digits + capitals + small + rest)] if dash + digits + capitals + small + rest else []
    out = []
    for group in (dash + digits + capitals + rest, small):
        out += ["".join(group[i:i + CLASS_MAX]) for i in range(0, len(group), CLASS_MAX)]
    return [x for x in out if x]


def _git_patterns(wt: Path) -> list:
    """others_than for each folder of _git_open, as given and with links resolved: what is made there while
    the run lasts (another task's branch, another worktree's folder, git's commondir) is kept too."""
    return [p for folder, names in _git_open(wt) for f in full_paths([folder])
            for p in others_than(Path(f), names)]


def make_git_write_deny(wt: Path) -> None:
    """Create each path of git_write_deny that is missing, empty. On Linux the sandbox (bwrap) puts a device
    nobody can open where a listed path does not exist, and git then fails reading it: packed-refs, say,
    which a repository made with git init has only once refs are packed. Git takes an empty packed-refs
    as none. A path that exists is left as it is."""
    for f in _git_folder_deny(wt):
        if os.path.lexists(f) or f.name in GIT_OPS:  # an empty MERGE_HEAD would say a merge is under way
            continue
        try:
            if f.name in GIT_DENY_DIRS:
                f.mkdir()
            else:
                os.close(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        except FileExistsError:  # made meanwhile, by git say
            pass
# A linked worktree's .git is a one-line file (gitdir: <folder>) that tells git where the worktree's
# history and settings live. Whatever runs in the worktree could point it at a git folder with hooks
# or settings of its own, which the next git command hansa runs there would obey, outside any sandbox.
# So hansa reads it as a plain file before each git command it runs in a worktree, against the line
# it took from the repository when it made the worktree (.hansa/worktrees.json), and runs no git
# there when they differ.

class GitFileChanged(RuntimeError):
    """The worktree's .git file is not the one git wrote for it. str(): what the principal is told."""

    def __init__(self, wt: Path, found: str, expected: str) -> None:
        self.wt, self.found, self.expected = Path(wt), found, expected
        super().__init__(f"the worktree's .git file was changed: {found} instead of "
                         f"{expected.split(':', 1)[-1].strip()}; hansa ran no git in {wt}")


class GitFolderChanged(GitFileChanged):
    """What the worktree's .git file leads to is not what git made: its git folder's commondir or gitdir (the
    folder of the repository's settings and hooks, and the worktree's own .git), or a commondir in the common
    folder. str(): what the principal is told. `right`: what the file held, None where there was none. `aside`:
    what was found may be moved aside (and `right` written there) whatever its name: a branch's ref, a merge
    under way (git_file_changed)."""

    def __init__(self, wt: Path, path: Path, found: str, right, aside: bool = False) -> None:
        self.wt, self.path, self.found, self.right, self.aside = Path(wt), Path(path), found, right, aside
        self.expected = f"{path}: {'none' if right is None else right}"
        RuntimeError.__init__(self, f"the worktree's git folder was changed: {path} {found}; "
                                    f"hansa ran no git in {wt}")


def _plain_text(path: Path):
    """(what the file holds, stripped, or None, what was found), read as a plain file, never through a link."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "is gone"
    if not stat.S_ISREG(st.st_mode):
        return None, "is no longer a plain file"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as fh:
            return fh.read(4096).decode("utf-8", "replace").strip(), ""
    except OSError as e:
        return None, f"cannot be read ({e.strerror})"


def check_git_folder(wt: Path, line: str) -> None:
    """Raise GitFolderChanged unless the git folder the .git line `line` names is still as git made it: a
    folder under the common one's worktrees/, whose commondir leads back to that common folder and whose
    gitdir names this worktree's .git, and a common folder with no commondir of its own. Whatever writes
    there could otherwise lead hansa's git to settings and hooks of its making."""
    wt = Path(wt)
    admin = Path(line[len("gitdir:"):].strip())
    admin = admin if admin.is_absolute() else wt / admin
    try:
        st = os.lstat(admin)
    except OSError:
        st = None
    if st is None or not stat.S_ISDIR(st.st_mode):
        raise GitFolderChanged(wt, admin, "is gone" if st is None else "is no longer a folder", None)
    common = admin.resolve().parent.parent
    for name, right, wanted in (("commondir", "../..", common), ("gitdir", str(wt.resolve() / ".git"), wt.resolve() / ".git")):
        text, what = _plain_text(admin / name)
        if text is None:
            raise GitFolderChanged(wt, admin / name, what, right)
        if not text or (admin / text).resolve() != wanted:
            raise GitFolderChanged(wt, admin / name, f"now holds {text[:200]!r}", right)
    if os.path.lexists(common / "commondir"):  # git would take the repository's settings and hooks from there
        raise GitFolderChanged(wt, common / "commondir", "was made", None)
    # settings of this worktree's own, which git obeys once extensions.worktreeConfig is on: hansa makes it
    # empty (make_git_write_deny), and no worker may write it
    if os.path.lexists(admin / "config.worktree"):
        text, what = _plain_text(admin / "config.worktree")
        if text is None or text:
            raise GitFolderChanged(wt, admin / "config.worktree", what or f"now holds {text[:200]!r}", "")


def worktree_config_on(common: Path) -> bool:
    """Whether the repository's settings turn extensions.worktreeConfig on: git then also obeys each worktree's
    config.worktree. Read by git from that one file, with nothing it includes, and no repository around it."""
    try:
        with open(Path(common) / "config", "rb") as fh:
            if b"worktreeconfig" not in fh.read().lower():  # git spells names in any case; not there, not on
                return False
    except OSError:
        return False
    r = subprocess.run(["git", "config", "--file", str(Path(common) / "config"), "--type=bool", "--get",
                        "extensions.worktreeConfig"], cwd="/", capture_output=True, text=True, errors="replace",
                       env={**without_session(os.environ), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    return r.stdout.strip() == "true"


def check_git_settings(desk: Desk, wt: Path, line: str) -> None:
    """Raise GitFolderChanged when the repository's settings for worktrees are not as hansa first saw them (it
    remembers them, in .hansa/git-settings.json, the first time it runs git in one of its worktrees):
    extensions.worktreeConfig turned on since, or the common folder's config.worktree (the main checkout's,
    which git then obeys there) changed and not empty, as hansa makes it."""
    admin = Path(line[len("gitdir:"):].strip())
    common = (admin if admin.is_absolute() else Path(wt) / admin).resolve().parent.parent
    on = worktree_config_on(common)
    cw, cw_what = _plain_text(common / "config.worktree") if os.path.lexists(common / "config.worktree") else ("", "")
    first = (read_json(desk.state_dir / "git-settings.json", {}) or {}).get(str(common))
    if first is None:
        with desk.lock():
            seen = read_json(desk.state_dir / "git-settings.json", {}) or {}
            first = seen.setdefault(str(common), {"worktree_config": on, "config_worktree": cw})
            desk.state_dir.mkdir(mode=0o700, exist_ok=True)
            write_json(desk.state_dir / "git-settings.json", seen)
    if on and not first.get("worktree_config"):
        raise GitFolderChanged(wt, common / "config", "now turns extensions.worktreeConfig on, which hansa did not "
                                                      "see on before (git then obeys each worktree's config.worktree)", None)
    if cw is None or cw and cw != first.get("config_worktree"):
        raise GitFolderChanged(wt, common / "config.worktree", cw_what or f"now holds {cw[:200]!r}",
                               first.get("config_worktree") or "")


def check_head(desk: Desk, wt: Path, branch: str) -> None:
    """Raise GitFolderChanged unless the worktree's HEAD names `branch`, the one hansa made for its run: hansa
    commits and merges on whatever HEAD names, so a HEAD pointed at the base would move the base. Read as a
    plain file from the worktree's own git folder, after check_git_file."""
    check_git_file(desk, wt)
    head = own_git_folder(desk, wt) / "HEAD"
    right = f"ref: refs/heads/{branch}"
    text, what = _plain_text(head)
    if text != right:
        raise GitFolderChanged(wt, head, what or f"now holds {text[:200]!r}, not the task's branch {branch}", right)


def own_git_folder(desk: Desk, wt: Path) -> Path:
    """The worktree's own git folder, as the .git line hansa remembers for it names it (after check_git_file)."""
    admin = Path(expected_git_line(desk, Path(wt))[len("gitdir:"):].strip())
    return admin if admin.is_absolute() else Path(wt) / admin


def check_branch_ref(desk: Desk, wt: Path, branch: str) -> str:
    """The id `branch`'s ref holds, read as a plain file and never through a link: a plain commit id, or, when there
    is none, the one packed-refs (which nothing sandboxed may write) holds. Raise GitFolderChanged otherwise: a ref
    holding 'ref: refs/heads/main' would lead git, which follows it, from the run's branch onto the base, while HEAD
    still names the run's branch (check_head). After check_git_file.
    Put right (git_file_changed) to the last id the branch's log names, where it names one."""
    check_git_file(desk, wt)
    common = own_git_folder(desk, wt).resolve().parent.parent
    ref = common / "refs" / "heads" / branch
    if os.path.lexists(ref):
        text, what = _plain_text(ref)
        if text is not None and OID.fullmatch(text):
            return text
        raise GitFolderChanged(wt, ref, what or f"now holds {text[:200]!r}, not a commit id",
                               _last_logged(common, branch), aside=True)
    packed = _packed(common, f"refs/heads/{branch}")
    if not packed:
        raise GitFolderChanged(wt, ref, "is gone, and packed-refs does not hold it either",
                               _last_logged(common, branch), aside=True)
    return packed


def _packed(common: Path, ref: str) -> str:
    """The id packed-refs holds for `ref`, or ''."""
    try:
        if not stat.S_ISREG(os.lstat(common / "packed-refs").st_mode):
            return ""
        text = (common / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        oid, _, name = line.partition(" ")
        if name == ref and OID.fullmatch(oid):
            return oid
    return ""


def _ref_now(common: Path, branch: str):
    """(the id `branch`'s ref holds, or None, what was found), read as check_branch_ref reads it: the ref file's own
    contents, never through a link, or packed-refs when there is no ref file."""
    ref = common / "refs" / "heads" / branch
    if os.path.lexists(ref):
        text, what = _plain_text(ref)
        return (text, "") if text is not None and OID.fullmatch(text) else (
            None, what or f"now holds {text[:200]!r}, not a commit id")
    packed = _packed(common, f"refs/heads/{branch}")
    return (packed, "") if packed else (None, "is gone, and packed-refs does not hold it either")


def branch_holds(repo, m: dict) -> str:
    """'' when the task's branch still holds `head`, the commit hansa recorded as its work when its run ended
    (finish): what is verified, merged, continued from and shown is that commit, never whatever the branch's name
    leads to now. Else the line saying what the branch holds instead. The ref is read in the repository's common
    folder as a plain file, never through a link (_ref_now)."""
    branch = m.get("branch") or f"task/{m['id']}"
    try:
        common = Path(repo) / git("rev-parse", "--git-common-dir", cwd=repo)  # relative to repo, or absolute
    except (RuntimeError, OSError) as e:
        return f"{branch} cannot be read in {repo} ({str(e)[:200]})"
    text, what = _ref_now(common.resolve(), branch)
    if text == m.get("head"):
        return ""
    return (f"{branch} no longer holds {(m.get('head') or '')[:12]}, the commit hansa recorded as {m['id']}'s work "
            f"when its run ended: its ref {what or 'now holds ' + text}")


def _last_logged(common: Path, branch: str):
    """The id the branch's log last moved it to, or None."""
    log = common / "logs" / "refs" / "heads" / branch
    try:
        if not stat.S_ISREG(os.lstat(log).st_mode):
            return None
        with os.fdopen(os.open(log, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - 65536))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    new = lines[-1].split(" ")[1] if lines and len(lines[-1].split(" ")) > 1 else ""
    return new if OID.fullmatch(new) else None


def check_no_operation(desk: Desk, wt: Path, merging: str = "") -> str:
    """Raise GitFolderChanged when the worktree's own folder says a merge, cherry-pick, revert or rebase is under
    way (GIT_OPS): hansa starts none in a worker's or a verification's worktree but the one below, and git commit
    would take a MERGE_HEAD a worker wrote for a second parent. `merging`: the base's tip a `retry --update` run's
    merge left there (UPDATE_SCRIPT): that MERGE_HEAD, and its MERGE_MODE, are hansa's. Returns `merging` when that
    merge is under way, else ''. What was found is moved aside (git_file_changed). After check_git_file."""
    check_git_file(desk, wt)
    own, merged = own_git_folder(desk, wt), ""
    for name in GIT_OPS:
        p = own / name
        if not os.path.lexists(p):
            continue
        text, what = _plain_text(p)
        if merging and name == "MERGE_HEAD" and text == merging:
            merged = merging
            continue
        if merging and name == "MERGE_MODE" and text is not None:
            continue
        raise GitFolderChanged(wt, p, f"was made ({what or 'it holds ' + repr(text[:200])}): it says a merge, "
                                      f"cherry-pick, revert or rebase is under way, which hansa did not start "
                                      f"there", None, aside=True)
    if not merged and os.path.lexists(own / "MERGE_MODE"):  # a MERGE_MODE kept for a MERGE_HEAD that is not there
        raise GitFolderChanged(wt, own / "MERGE_MODE", "was made without hansa's merge", None, aside=True)
    return merged


def check_main_checkout(repo: Path) -> None:
    """For git in a checkout whose .git is a folder (the lane's own): raise RuntimeError when that folder holds
    a commondir, which git would follow to settings and hooks elsewhere. Git makes none there."""
    dot = Path(repo) / ".git"
    try:
        is_dir = stat.S_ISDIR(os.lstat(dot).st_mode)
    except OSError:
        return
    if is_dir and os.path.lexists(dot / "commondir"):
        raise RuntimeError(f"{dot / 'commondir'} was made, which git does not make there: it would lead git to "
                           f"another folder's settings and hooks, so hansa runs no git in {repo}; look at it and "
                           f"remove it to go on")


def _known_git_files(desk: Desk) -> dict:
    return read_json(desk.state_dir / "worktrees.json", {}) or {}


def _remember_git_file(desk: Desk, wt: Path, line) -> None:
    with desk.lock():
        known = _known_git_files(desk)
        if line:
            known[str(wt)] = line
        elif str(wt) not in known:
            return
        else:
            del known[str(wt)]
        desk.state_dir.mkdir(mode=0o700, exist_ok=True)
        write_json(desk.state_dir / "worktrees.json", known)


def git_admin_dirs(repo: Path, wt: Path) -> list:
    """The folders under the repository's worktrees/ whose gitdir file names this worktree's .git:
    the worktree's own git folder, found from the repository and not from the worktree."""
    common = Path(repo) / git("rev-parse", "--git-common-dir", cwd=repo)  # relative to repo, or absolute
    target, found = Path(wt).resolve() / ".git", []
    for d in sorted((common / "worktrees").iterdir()) if (common / "worktrees").is_dir() else []:
        try:
            named = Path((d / "gitdir").read_text(encoding="utf-8").strip())
        except OSError:
            continue
        if (named if named.is_absolute() else d / named).resolve() == target:
            found.append(d.resolve())
    return found


def _read_git_file(wt: Path):
    """(line, what was found) for the worktree's .git, read as a plain file and never through git;
    line is None when it is not a regular file."""
    dot = Path(wt) / ".git"
    try:
        st = os.lstat(dot)
    except FileNotFoundError:
        return None, "it is gone"
    if stat.S_ISLNK(st.st_mode):
        return None, f"it is now a link to {os.readlink(dot)}"
    if stat.S_ISDIR(st.st_mode):
        return None, "it is now a folder"
    if not stat.S_ISREG(st.st_mode):
        return None, "it is no longer a plain file"
    try:
        with os.fdopen(os.open(dot, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as fh:
            line = fh.read(4096).decode("utf-8", "replace").strip()
    except OSError as e:
        return None, f"it cannot be read ({e.strerror})"
    where = line[len("gitdir:"):].strip() if line.startswith("gitdir:") else ""
    return line, f"it now points to {where}" if where else f"it now holds {line[:100]!r}"


def expected_git_line(desk: Desk, wt: Path, repo=None):
    """The gitdir line git wrote for this worktree: remembered when hansa made it, or else found from the
    lane's repository (a worktree made before hansa remembered them) and remembered then. None: unknown."""
    line = _known_git_files(desk).get(str(wt))
    if line or repo is None:
        return line
    try:
        dirs = git_admin_dirs(Path(repo), Path(wt))
    except (RuntimeError, OSError):
        return None
    if len(dirs) != 1:  # none, or another folder names it too: which one is git's cannot be told
        return None
    line, now_line = f"gitdir: {dirs[0]}", _read_git_file(Path(wt))[0]
    if now_line and now_line.startswith("gitdir:"):  # the same folder written another way (relative, say)
        written = Path(now_line[len("gitdir:"):].strip())
        if (written if written.is_absolute() else Path(wt) / written).resolve() == dirs[0]:
            line = now_line
    _remember_git_file(desk, Path(wt), line)
    return line


def check_git_file(desk: Desk, wt: Path, repo=None) -> None:
    """Raise GitFileChanged unless the worktree's .git is still the regular file holding the line git
    wrote for it. hansa runs it before each git command it runs in a worktree."""
    wt = Path(wt)
    line = expected_git_line(desk, wt, repo)
    if not line:
        raise RuntimeError(f"hansa does not know which git folder {wt} belongs to, so it runs no git there")
    found, what = _read_git_file(wt)
    if found != line:
        raise GitFileChanged(wt, what, line)
    check_git_folder(wt, line)
    check_git_settings(desk, wt, line)


def git_file_changed(desk: Desk, tid: str, e: GitFileChanged) -> str:
    """After a worktree's .git was found changed: keep what was found in the task's raw folder, put the
    right file back so the lane works again, record it, and say it in plain words."""
    dot = e.wt / ".git"
    keep = desk.raw_dir(tid) / f"worktree-git-{int(time.time() * 1000)}"
    keep.mkdir(parents=True, exist_ok=True)
    if isinstance(e, GitFolderChanged):  # a commondir or gitdir: what was found is kept, git's line put back
        write_text(keep / "what-was-found.txt", f"{e.path}: {e.found}\nexpected: {e.expected}\n")
        text = _plain_text(e.path)[0]
        target = e.path.parent / text if text and e.path.name == "commondir" else None
        for name in ("config", "hooks") if target else ():  # the settings and hooks hansa's git would have run
            try:
                if (target / name).is_dir():
                    shutil.copytree(target / name, keep / name, symlinks=True, copy_function=copy_file)
                elif (target / name).is_file():
                    copy_file(target / name, keep / name)
            except OSError:
                pass
        fixable = e.path.parent.is_dir() and (
            e.aside and (os.path.lexists(e.path) or e.right is not None)
            or e.path.name in ("commondir", "gitdir", "config.worktree", "HEAD") and not os.path.isdir(e.path))
        if fixable:
            if os.path.lexists(e.path):
                shutil.move(str(e.path), str(keep / f"found.{e.path.name}"))
            if e.right is not None:
                e.path.write_text(e.right + "\n" if e.right else "", encoding="utf-8")
        desk.event("worktree_git_changed", task=tid, worktree=str(e.wt), found=f"{e.path} {e.found}",
                   expected=e.expected)
        return (f"{e}. What was found is kept in .hansa/runs/{tid}/{keep.name}; " +
                ("the right file is back, so the lane's next task runs normally" if fixable else
                 "it is left as it was found, and hansa runs no git there until it is put right"))
    write_text(keep / "what-was-found.txt", f"{dot}: {e.found}\nexpected: {e.expected}\n")
    if e.found.startswith("it now points to "):  # the settings and hooks hansa's git would have run
        target = Path(e.found[len("it now points to "):])
        target = target if target.is_absolute() else e.wt / target
        for name in ("config", "hooks"):
            try:
                if (target / name).is_dir():
                    shutil.copytree(target / name, keep / name, symlinks=True, copy_function=copy_file)
                elif (target / name).is_file():
                    copy_file(target / name, keep / name)
            except OSError:
                pass
    if os.path.lexists(dot):
        shutil.move(str(dot), str(keep / "found.git"))
    dot.write_text(e.expected + "\n", encoding="utf-8")
    desk.event("worktree_git_changed", task=tid, worktree=str(e.wt), found=e.found, expected=e.expected)
    return (f"{e}. What was found is kept in .hansa/runs/{tid}/{keep.name}; the right file is back, "
            f"so the lane's next task runs normally")


def wgit(desk: Desk, wt: Path, *args, env=None, stdin=None, raw=False) -> str:
    """git in a worktree, run only after its .git file is checked."""
    check_git_file(desk, wt)
    return git(*args, cwd=wt, env=env, stdin=stdin, raw=raw)


def sandbox_leftovers(desk: Desk, wt: Path) -> list:
    """Untracked files a worker's sandbox left in the worktree: under .claude/ its .cc-writes and the empty
    placeholders for what it protects, and at the top the empty SANDBOX_PLACEHOLDERS and project settings
    names. Nobody's work, so never committed."""
    top = (*SANDBOX_PLACEHOLDERS, *PROJECT_SETTINGS_NAMES)
    out = wgit(desk, wt, "ls-files", "--others", "--exclude-standard", "-z", "--",
               *(f":(top,literal){n}" for n in top))
    return [f for f in out.split("\0") if f and (f.startswith(".claude/") or f in top)
            and (Path(f).name == ".cc-writes" or (wt / f).is_file() and not (wt / f).is_symlink()
                 and (wt / f).stat().st_size == 0)]


class SandboxPathChanged(RuntimeError):
    """The index changes project settings or a path the worker's sandbox protects on disk."""


def sandbox_protected(path: str) -> bool:
    parts = path.lower().split("/")
    return parts[0] in SANDBOX_PROTECTED_PATHS or any(p in PROJECT_SETTINGS_NAMES for p in parts)


class RepositoryInside(SandboxPathChanged):
    """The worktree holds a repository inside it that its commit does not hold as a submodule, or its index adds or
    changes a submodule's commit: git, run there by hansa, would run git under that repository's config."""


# What git takes for a .git entry: in any case, and on macOS with the characters HFS+ ignores in a name
_HFS_IGNORED = project_files._HFS_IGNORED
_nfc = project_files.nfc


def gitlinks(desk: Desk, wt: Path, *revs) -> dict:
    """{path: {commit ids}}: the submodules the commits hold, read from their trees alone (no file of the worktree)."""
    out = {}
    for rev in filter(None, revs):
        for e in wgit(desk, wt, "ls-tree", "-r", "-z", "--full-tree", rev).split("\0"):
            if e.startswith("160000 "):
                info, path = e.split("\t", 1)
                out.setdefault(path, set()).add(info.split()[2])
    return out


def index_gitlinks(desk: Desk, wt: Path, env=None) -> dict:
    """{path: commit id}: the submodules the index names, read from the index alone (git looks into none)."""
    out = {}
    for e in wgit(desk, wt, "ls-files", "--stage", "-z", env=env).split("\0"):
        if e.startswith("160000 "):
            info, path = e.split("\t", 1)
            out[path] = info.split()[1]
    return out


def repos_inside(desk: Desk, wt: Path, places) -> list:
    """The folders below the worktree's top that hold a .git entry (a folder, a file or a link), found by hansa's own
    walk (lstat, no link followed, no git), but for `places` (the submodules' paths, never walked into) and those the
    worktree ignores: git looks into none of these. Sorted, relative, with /. The walk is project_files.walk, which
    finds the project settings a run loads (clear_project_files) as well."""
    found = project_files.walk(wt, places)[0]
    ignored = set()
    for i in range(0, len(found), 200):  # git skips an ignored folder; one it cannot match stays found
        try:
            ignored |= set(wgit(desk, wt, "check-ignore", "-z", "--stdin",
                                stdin="".join(f"{p}\0" for p in found[i:i + 200])).split("\0"))
        except GitFileChanged:
            raise
        except RuntimeError:  # none ignored (git says so with an error)
            pass
    return [p for p in found if p not in ignored]


def _changed_gitlinks(held: dict, index: dict) -> list:
    return sorted({p for p, c in index.items() if c not in held.get(p, ())} | {p for p in held if p not in index})


def refuse_repos_inside(desk: Desk, wt: Path, revs) -> dict:
    """Refuse (RepositoryInside) a worktree that holds a repository inside it, or whose index adds, changes or removes
    a submodule, against the commits `revs` (the run's start, and a merge hansa made there). Checked before hansa's
    git scans the worktree at a run's end; returns the submodules they hold ({path: ids})."""
    held = gitlinks(desk, wt, *revs)
    found = sorted({*repos_inside(desk, wt, held), *_changed_gitlinks(held, index_gitlinks(desk, wt))})
    if found:
        more = f" (and {len(found) - 5} more)" if len(found) > 5 else ""
        raise RepositoryInside(f"refusing to commit: the worktree holds a repository inside it, at {', '.join(found[:5])}"
                               f"{more}; nothing was committed. Git history is hansa's: remove them, "
                               "then run the task again")
    return held


def clear_repos_inside(desk: Desk, wt: Path, rev: str) -> list:
    """Before a run starts and when a worktree is cleaned: remove the .git entry of each repository inside the worktree
    that commit `rev` does not hold as a submodule (hansa removes it, not git), and put back the index's submodules to
    rev's. Returns the folders it removed one from, and the submodules put back."""
    held = gitlinks(desk, wt, rev)
    found = repos_inside(desk, wt, held)
    for rel in found:
        with os.scandir(wt / rel) as it:
            dots = [d for d in it if d.name.translate(_HFS_IGNORED).lower() == ".git"]
        for d in dots:
            try:
                if d.is_dir(follow_symlinks=False):
                    shutil.rmtree(d.path)
                else:
                    os.unlink(d.path)
            except OSError as e:
                raise RuntimeError(f"cannot remove the repository inside the worktree at {rel}: {e.strerror or e}") \
                    from None
    changed = _changed_gitlinks(held, index_gitlinks(desk, wt))
    for i in range(0, len(changed), 200):
        wgit(desk, wt, "reset", "-q", rev, "--", *(f":(top,literal){p}" for p in changed[i:i + 200]))
    return sorted({*found, *changed})


# In a run's raw folder: the start commit's project settings (project_files.manifest), for the lane's setup's
# wrapper, and what that wrapper did after the setup ({removed, restored, error})
PROJECT_FILES_MANIFEST = "project-files.json"
PROJECT_FILES_DONE = "project-files-done.json"


def project_held(desk: Desk, wt: Path, rev: str) -> dict:
    """The entries of commit `rev` at the project paths a run loads (project_files.NAMES, at any depth):
    {path: (git mode, content or a link's target)}, read from git's objects alone."""
    found = {}
    for e in wgit(desk, wt, "ls-tree", "-r", "-z", "--full-tree", rev).split("\0"):
        if e:
            info, path = e.split("\t", 1)
            mode, kind, oid = info.split()
            if kind == "blob" and project_files.is_project_path(path):
                found[path] = (mode, oid)
    data, ids = {}, sorted({o for _, o in found.values()})
    out = wgit(desk, wt, "cat-file", "--batch", stdin="".join(f"{o}\n" for o in ids).encode(), raw=True) if ids else b""
    at = 0
    while at < len(out):
        nl = out.index(b"\n", at)
        oid, _, size = out[at:nl].decode().split()
        data[oid] = out[nl + 1:nl + 1 + int(size)]
        at = nl + 2 + int(size)
    return {p: (m, data[o]) for p, (m, o) in found.items()}


def clear_project_files(desk: Desk, wt: Path, tid: str, rev: str) -> dict:
    """Just before a run's provider starts: make the project settings in the worktree exactly commit `rev`'s
    (project_files.settle: hansa removes what it does not hold, and puts back what it holds otherwise, no link
    followed, no git), and keep rev's for the wrapper that does it again after the lane's setup (with_setup). Records
    what it did (note_project_files); a removal that fails raises RuntimeError, one sentence: the run does not start."""
    held, places = project_held(desk, wt, rev), gitlinks(desk, wt, rev)
    try:
        done = project_files.settle(wt, held, places)
    except OSError as e:
        raise RuntimeError(project_files.failure(e)) from None
    write_json(desk.raw_dir(tid) / PROJECT_FILES_MANIFEST, project_files.manifest(held, places))
    note_project_files(desk, tid, done)
    return done


def note_project_files(desk: Desk, tid: str, done: dict) -> None:
    """Add what clearing the project settings removed and put back to the task's record (project_files), for show:
    each path once, though the clearing after the lane's setup may meet again what the one before it did."""
    if not (done.get("removed") or done.get("restored")):
        return
    desk.change(tid, lambda m: {"project_files": {k: list(dict.fromkeys(
        [*((m.get("project_files") or {}).get(k) or []), *(done.get(k) or [])])) for k in ("removed", "restored")}})
    desk.event("project_files_cleared", task=tid, removed=(done.get("removed") or [])[:20],
               restored=(done.get("restored") or [])[:20])


def add_all(desk: Desk, wt: Path, places=(), env=None) -> None:
    """git add -A, but for the paths `places` (the submodules', and repositories inside the worktree): git never looks
    into them, so none changes."""
    wgit(desk, wt, "add", "-A", *(("--", ".", *(f":(exclude,top,literal){p}" for p in places)) if places else ()),
         env=env)


def stage_work(desk: Desk, wt: Path, old: str, merged=()) -> list:
    """Stage work, leave out placeholders and refuse protected changes, and a tree the files do not hold, before any
    commit or lane removal (stage_tree). Returns the paths the staged tree changes from `old`."""
    return stage_tree(desk, wt, old, merged)[1]


def files_differ(desk: Desk, wt: Path, tree: str, places=()) -> list:
    """The paths of `tree` whose files in the worktree hold something else (or nothing), found with an index of its own
    that has `tree` alone, with no flag and no cached file information: git hashes every file it holds from the disk.
    The worktree's index is neither read nor written; the paths `places` (the submodules') are never looked into."""
    with tempfile.TemporaryDirectory(prefix="hansa-index-") as t:
        env = {"GIT_INDEX_FILE": os.path.join(t, "index")}
        wgit(desk, wt, "read-tree", tree, env=env)
        wgit(desk, wt, "add", "-u", "--", ".", *(f":(exclude,top,literal){p}" for p in places), env=env)
        found = wgit(desk, wt, "write-tree", env=env)
    if found == tree:
        return []
    return [p for p in wgit(desk, wt, "diff-tree", "-r", "--name-only", "--no-renames", "-z", tree, found).split("\0")
            if p]


def clear_index_flags(desk: Desk, wt: Path) -> None:
    """Take git's skip-worktree and assume-unchanged marks off the worktree's index entries: before a run starts there
    (ready_worktree), and once a commit's tree is found to be what the files hold (commit_work). git then reads those
    files again, so what a run leaves is set aside or committed as its files are."""
    skip, valid = [], []
    for e in wgit(desk, wt, "ls-files", "-v", "-z").split("\0"):
        if len(e) > 2:
            tag, path = e[0], e[2:]
            if tag in "Ss":
                skip.append(path)
            if tag.islower():
                valid.append(path)
    for flag, paths in (("--no-skip-worktree", skip), ("--no-assume-unchanged", valid)):
        if paths:
            wgit(desk, wt, "update-index", flag, "-z", "--stdin", stdin="".join(f"{p}\0" for p in paths))


def stage_tree(desk: Desk, wt: Path, old: str, merged=()) -> tuple:
    """Stage work (git add -A), leave out placeholders, write the index's tree once, and refuse (SandboxPathChanged)
    that tree when it changes protected paths against `old`, or when it holds something other than the files in the
    worktree, which is what the lane's check tests. A repository inside the worktree is refused before git scans it
    (RepositoryInside), and the submodules are never staged. Returns (the tree, the paths it changes from old): what
    is committed is exactly this tree."""
    held = refuse_repos_inside(desk, wt, (old, *merged))
    places = held
    left = sandbox_leftovers(desk, wt)  # untracked until the add
    add_all(desk, wt, held)
    # A worker's git add may already have staged the sandbox's empty placeholders. Inspect the index,
    # not the disk: skip-worktree can hide an entry whose blob was put there with update-index.
    held = set(wgit(desk, wt, "ls-tree", "-r", "--name-only", "-z", old).split("\0"))
    for entry in wgit(desk, wt, "ls-files", "--stage", "-z").split("\0"):
        if not entry:
            continue
        info, path = entry.split("\t", 1)
        mode, blob, stage = info.split()
        # Only the old protected roots and exact top-level settings names can be placeholders.
        # A nested project settings file, even empty, is the worker's change on Linux.
        placeholder = path.split("/", 1)[0].lower() in SANDBOX_PROTECTED_PATHS or path in PROJECT_SETTINGS_NAMES
        if placeholder and path not in held and stage == "0" and mode in ("100644", "100755") \
                and wgit(desk, wt, "cat-file", "-s", blob) == "0":
            left.append(path)
    if left:
        wgit(desk, wt, "update-index", "--force-remove", "--", *dict.fromkeys(left))
    tree = wgit(desk, wt, "write-tree")  # read once: what is checked below is what is committed

    def changed(rev):
        return [p for p in wgit(desk, wt, "diff-tree", "-r", "--name-only", "--no-renames", "-z", rev, tree).split("\0")
                if p]

    paths = changed(old)
    refused = {p for p in paths if sandbox_protected(p)}
    for base in merged:  # content AND mode (including absence) equal to the merged base came from it
        refused.intersection_update(changed(base))
    if refused:
        raise SandboxPathChanged(
            f"refusing to commit changes to protected paths: {', '.join(sorted(refused))}; "
            "workers may not change these paths in a task; "
            "nothing was committed; the work is left staged. To change these paths, ask the principal: "
            "they change them outside a task")
    differ = files_differ(desk, wt, tree, places)
    if differ:
        more = f" (and {len(differ) - 20} more)" if len(differ) > 20 else ""
        raise SandboxPathChanged(
            f"refusing to commit: the index holds versions the files do not: {', '.join(differ[:20])}{more}; "
            "nothing was committed; the work is left staged. Hansa commits what the files hold, which is what the "
            "lane's check tests; git's skip-worktree or assume-unchanged mark on an index entry keeps git add from "
            "reading its file. Hansa takes these marks off before the lane's next run starts; elsewhere "
            "git update-index --no-skip-worktree (and --no-assume-unchanged) takes them off")
    return tree, paths


def commit_work(desk: Desk, wt: Path, message: str, branch: str, merged=(), ident=None) -> str:
    """Commit everything changed in the worktree but what a sandbox left there on `branch`, the one hansa made for
    the run; nothing when that is all and nothing is `merged`. The commit is made of the tree stage_tree wrote from the
    index and checked against the files (the index's skip-worktree and assume-unchanged marks are cleared then), with
    the branch's
    tip (and `merged`, a merge hansa made there) for parents, never with a MERGE_HEAD git would take from the
    worktree's folder, and exactly that branch is moved, from that tip to it, with update-ref's check of the old id
    and without following a link. The tip is the id the branch's ref file (or packed-refs) holds, read by
    check_branch_ref, never through a link: one made in the meantime fails update-ref's check. Afterwards the ref
    must hold the new commit, whose first parent is that tip; otherwise GitFolderChanged, the ref is put back to
    the tip (git_file_changed) and the work is left staged. What a merge left there is cleared then. Returns the
    commit the branch then holds: the new one, or the tip when nothing was committed (finish records it). ident:
    the author and committer (identity_env of the lane)."""
    old = check_branch_ref(desk, wt, branch)
    tree, paths = stage_tree(desk, wt, old, merged)
    clear_index_flags(desk, wt)  # the index holds what the files hold: its marks no longer hide anything
    if not paths and not merged:
        return old
    ref = f"refs/heads/{branch}"
    new = wgit(desk, wt, "commit-tree", tree, "-p", old,
               *(a for m in merged for a in ("-p", m)), "-m", message.strip(), env=ident)
    common = own_git_folder(desk, wt).resolve().parent.parent
    path = common / "refs" / "heads" / branch
    try:
        wgit(desk, wt, "update-ref", "--no-deref", "-m", f"commit: {(message.strip().splitlines() or [''])[0]}",
             ref, new, old)
    except RuntimeError as e:
        text, what = _plain_text(path)
        if text == old or what == "is gone" and _packed(common, ref) == old:
            raise  # the ref is as hansa read it: git failed for another reason
        raise GitFolderChanged(wt, path, f"changed while hansa committed: it {what or 'now holds ' + repr(text[:200])}"
                                         f", not {old}; the work is left staged", old, aside=True) from e
    text, what = _plain_text(path)
    parent = wgit(desk, wt, "rev-list", "--parents", "-n", "1", new).split()[1:2]
    if text != new or parent != [old]:
        raise GitFolderChanged(wt, path, f"changed while hansa committed: it {what or 'now holds ' + repr(text[:200])}"
                                         f", not {new}, a commit on {old}; the work is left staged", old, aside=True)
    own = own_git_folder(desk, wt)
    for name in GIT_MERGE_LEFT:
        if os.path.isfile(own / name) and not os.path.islink(own / name):
            (own / name).unlink()
    return new


def words_in_merge(desk: Desk, repo, tip: str, commit: str, message: str = "", lane=None, lane_name: str = "") -> list:
    """Where a task's merge into the base would hold one of the principal's release_forbidden words, matched as a
    release matches them (release.words_in): the commits from commit that the base (at tip) does not hold, their
    messages, identities, file names and added lines; and, for a merge not made yet (message given), its message
    and the lane's identity, which hansa gives it. Also checks every added line when release_mailboxes is on.
    [] when the list is empty and the mailbox rule is off."""
    settings = desk.settings()
    from .release import lane_words, words_in
    words = lane_words(settings, lane_name)
    mailboxes = settings.get("release_mailboxes", False)
    if not words and not mailboxes:
        return []
    texts = []
    if message:
        name, email, _ = lane_identity(lane)
        texts = [("merge message", message), ("merge author and committer", f"{name} <{email}>")]
    return words_in(repo, [commit, f"^{tip}", "--"], words, texts, mailboxes,
                    settings.get("release_mailbox_allow") or [])[0]


def words_text(desk: Desk, tid: str, hits: list) -> str:
    """What hansa says when a task's merge holds forbidden words: the words, the places, and what to do."""
    from .release import hits_text, mailbox_refusal
    mailbox = mailbox_refusal(desk, hits, tid)
    if mailbox:
        return f"the change in {tid} is not merged: {mailbox}"
    if any(h.get("kind") == "pattern_limit" for h in hits):
        return (f"the change in {tid} is not merged:\n{hits_text(desk, hits)}\n"
                f"For words found in the history, take them out with hansa retry {tid} --fresh \"...\", "
                "or ask the principal (hansa ask). More: hansa help forbidden-words")
    return (f"the change in {tid} holds words the principal keeps from going out (release_forbidden), so it is not "
            f"merged: once on the base branch, its history would keep them\n{hits_text(desk, hits)}\nTake them out with "
            f"hansa retry {tid} --fresh \"...\" (a retry that continues from {tid} keeps its commits; a word in the "
            f"title or in the lane's merge_message or identity: add the task again with another --title, or change "
            f"the lane), or ask the principal about the words (hansa ask). More: hansa help forbidden-words")


def keys_in_change(desk: Desk, cwd, base: str, head: str) -> list:
    """Providers whose stored key is in a change: in its files, binary ones too, or its commit messages."""
    r = subprocess.run(["git", *git_settings(cwd), "log", "-p", "-m", "--text", "--no-ext-diff", "--no-textconv",
                        "--format=%B", f"{base}..{head}"], cwd=str(cwd),
                       capture_output=True)  # -m: what a merge commit changes itself counts too
    return desk.keys_in(r.stdout.decode("utf-8", "replace"))


MARKER_LINE = re.compile(r"^(.*):(\d+): leftover conflict marker$", re.M)


def markers_in_change(cwd, base: str, head: str) -> dict:
    """Git's conflict markers a change adds, as {file: [line numbers at head]}: the lines `git diff --check`
    calls a leftover conflict marker, less a ======= (or |||||||) line outside a <<<<<<< ... >>>>>>> block,
    such as a Markdown heading's underline."""
    r = subprocess.run(["git", "-c", "core.quotePath=false", *git_settings(cwd), "diff", "--check", "--no-ext-diff",
                        "--no-textconv", base, head], cwd=str(cwd),
                       capture_output=True, text=True, errors="replace",
                       env={**without_session(os.environ), "LC_ALL": "C"})  # MARKER_LINE reads git's English diagnostic
    flagged = {}
    for f, n in MARKER_LINE.findall(r.stdout):
        flagged.setdefault(f, []).append(int(n))
    out = {}
    for f, lines in flagged.items():
        shown = subprocess.run(["git", *git_settings(cwd), "show", f"{head}:{f}"], cwd=str(cwd), capture_output=True)
        text = shown.stdout.decode("utf-8", "replace").splitlines()
        blocks, top = [], None
        for n, x in enumerate(text, 1):
            if x.startswith("<<<<<<<"):
                top = n
            elif x.startswith(">>>>>>>") and top is not None:
                blocks.append((top, n))
                top = None
        found = [n for n in lines if n <= len(text) and (text[n - 1][:1] in "<>"
                                                         or any(a < n < b for a, b in blocks))]
        if found:
            out[f] = found
    return out


MARKERS_ON_PURPOSE = ("If those lines are there on purpose (a test fixture, say), mark the files with "
                      "conflict-marker-size in the base's .gitattributes (`path/to/fixture.txt "
                      "conflict-marker-size=100`), which git's check honours, and merge again.")


def markers_text(markers: dict, *, name_text=str) -> str:
    """Where a change's conflict markers are, in words: `a.txt lines 1, 3, 5; b.txt line 2`."""
    return "; ".join(f"{name_text(f)} line{'s' if len(ns) > 1 else ''} {', '.join(map(str, ns[:12]))}"
                     + (" ..." if len(ns) > 12 else "") for f, ns in markers.items())


def ready_worktree(desk: Desk, repo: Path, wt: Path, tid: str, start: str) -> dict:
    """Make the worktree if it is not there yet, check its .git file, and set aside what was left in it: in git stash,
    unless it is what the last task there kept under its own ref already (then it is cleared). Returns where it went:
    {"stash": its commit, "after": the last task that ran there, "untracked": whether it holds new files}, or {}."""
    if not wt.exists():
        _remember_git_file(desk, wt, None)  # removed by hand: a new one gets its own line
    if not os.path.lexists(wt / ".git") and not expected_git_line(desk, wt):
        wt.parent.mkdir(parents=True, exist_ok=True)
        git("worktree", "add", "--detach", str(wt), start, cwd=repo)
    try:
        check_git_file(desk, wt, repo)  # also finds and remembers the line of a worktree just made
    except GitFileChanged as e:  # changed since the last task ended: this one does not start, the next one can
        raise RuntimeError(git_file_changed(desk, tid, e)) from None
    try:  # every git call of this preparation: an error of git's holds the lane, it does not fail the task
        removed = clear_repos_inside(desk, wt, "HEAD")  # what git would look into: never set aside, nor left
        if removed:
            desk.event("repository_inside_removed", task=tid, worktree=str(wt), paths=removed[:20])
        if merge_in_progress(desk, wt):  # a merge left half done cannot be set aside
            wgit(desk, wt, "merge", "--abort")
        clear_index_flags(desk, wt)  # git hides no file from what is set aside, nor from the run's commit
        if not wgit(desk, wt, "status", "--porcelain", NO_SUBMODULES):
            return {}
        before = last_task_in(desk, wt, tid)
        if (before or {}).get("state") == "blocked":  # what a blocked run left is never kept under a ref (block)
            clean_worktree(desk, wt, "HEAD")
            return {}
        ref = (before or {}).get("kept_ref") or (before or {}).get("scratch_ref")
        if ref and kept_under(desk, wt, ref):  # kept already, when hansa could not clear it then: cleared now
            clean_worktree(desk, wt, "HEAD")
            return {}
        wgit(desk, wt, "stash", "push", "--include-untracked", "-m", f"hansa: left over before {tid}")
        stash = wgit(desk, wt, "rev-parse", "-q", "--verify", "refs/stash")
        try:
            untracked = bool(wgit(desk, wt, "rev-parse", "-q", "--verify", f"{stash}^3"))
        except GitFileChanged:
            raise
        except RuntimeError:
            untracked = False
        return {"stash": stash, "after": (before or {}).get("id", ""), "untracked": untracked}
    except GitFileChanged:
        raise
    except RuntimeError as e:  # a file in it git cannot read, say: the lane's problem, not the task's
        raise LaneCannotStart(f"git cannot prepare its worktree {wt}: {e}", "worktree") from None


def last_task_in(desk: Desk, wt: Path, tid: str) -> dict | None:
    """The task that ran last in the worktree, other than tid: as far as hansa knows, the one that left what is there."""
    here = os.path.realpath(wt)
    ran = [m for m in desk.tasks() if m.get("id") != tid and m.get("worktree") and isinstance(m.get("finished"), (int, float))
           and os.path.realpath(m["worktree"]) == here]
    return max(ran, key=lambda m: m["finished"], default=None)


def snapshot_tree(desk: Desk, wt: Path, head: str) -> str:
    """The tree of everything in the worktree, as git add -A would stage it on `head`, made with an index of its own:
    the worktree's index is neither read nor written, so a locked one does not stop it. The submodules `head` holds stay
    as it has them, and a repository inside the worktree is left out."""
    held = gitlinks(desk, wt, head)
    with tempfile.TemporaryDirectory(prefix="hansa-index-") as t:
        env = {"GIT_INDEX_FILE": os.path.join(t, "index")}
        wgit(desk, wt, "read-tree", head, env=env)
        add_all(desk, wt, [*held, *repos_inside(desk, wt, held)], env=env)
        return wgit(desk, wt, "write-tree", env=env)


def keep_aside(desk: Desk, wt: Path, head: str, ref: str, message: str) -> None:
    """Keep what is in the worktree as a commit on `head` under `ref`; neither the branch nor refs/stash moves."""
    commit = wgit(desk, wt, "commit-tree", snapshot_tree(desk, wt, head), "-p", head, "-m", message)
    wgit(desk, wt, "update-ref", ref, commit)


def kept_under(desk: Desk, wt: Path, ref: str) -> bool:
    """Whether what is in the worktree now is exactly what `ref` keeps."""
    try:
        return wgit(desk, wt, "rev-parse", f"{ref}^{{tree}}") == snapshot_tree(desk, wt, "HEAD")
    except GitFileChanged:
        raise
    except RuntimeError:
        return False


def clean_worktree(desk: Desk, wt: Path, head: str) -> None:
    wgit(desk, wt, "reset", "--hard", head)
    clear_repos_inside(desk, wt, head)  # git clean leaves a repository inside the worktree
    wgit(desk, wt, "clean", "-fd")


def keep_work(desk: Desk, wt: Path, tid: str) -> dict:
    """After hansa could not commit a task's work: keep what is in the worktree under refs/hansa/kept/ID, and clear the
    worktree when git lets it (else the next task does, ready_worktree). The fields finish records: kept_ref, or
    kept_error with git's words; {} when the worktree holds nothing."""
    ref = f"refs/hansa/kept/{tid}"
    try:
        if not wgit(desk, wt, "status", "--porcelain", NO_SUBMODULES):
            return {}
        head = wgit(desk, wt, "rev-parse", "HEAD")
        keep_aside(desk, wt, head, ref, f"hansa: {tid}'s work, which hansa could not commit")
    except (RuntimeError, OSError) as e:
        return {"kept_error": desk.redact(str(e))[:600]}
    try:
        clean_worktree(desk, wt, head)
    except (RuntimeError, OSError):
        pass
    return {"kept_ref": ref}


def git_first_line(e: BaseException) -> str:
    """git's first line in an error of git(): without hansa's `git CMD failed: ` in front of it."""
    lines = [x for x in str(e).splitlines() if x.strip()]
    return re.sub(r"^git .*? failed: ", "", lines[0]) if lines else str(e)


def merge_in_progress(desk: Desk, wt: Path) -> bool:
    try:
        return bool(wgit(desk, wt, "rev-parse", "-q", "--verify", "MERGE_HEAD"))
    except GitFileChanged:
        raise
    except RuntimeError:
        return False


def conflicted_files(run) -> list:
    """The files a failed merge left unmerged; run: git in the checkout where it failed."""
    try:
        # read from the index alone: a diff of the worktree would look into its submodules
        return list(dict.fromkeys(e.split("\t", 1)[1] for e in run("ls-files", "--unmerged", "-z").split("\0") if e))
    except GitFileChanged:
        raise
    except RuntimeError:
        return []


CONFLICT_FILE_BYTES = 64 * 1024 * 1024


def conflict_places(cwd: Path, files: list, most_files: int = 10, most_lines: int = 16) -> str:
    """Where the two sides of a failed merge meet, read from its files before the merge is aborted: for each
    file, the lines of each conflict with their numbers."""
    out = []
    for f in files[:most_files]:
        p = Path(cwd) / f
        blocks, top, shown = [], None, []
        try:  # a link is not followed: what it points to is not the change's
            info = os.lstat(p)
            if stat.S_ISREG(info.st_mode):
                if info.st_size > CONFLICT_FILE_BYTES:
                    out.append(f"  {f}: too big to look into (over 64 MB)")
                    continue
                with p.open("r", encoding="utf-8", errors="replace") as text:
                    for n, x in enumerate(text, 1):
                        x = x.rstrip("\r\n")
                        if x.startswith("<<<<<<<") and top is None:
                            top, shown = n, []
                        if top is not None and len(shown) < most_lines:
                            shown.append((n, x[:160]))
                        if x.startswith(">>>>>>>") and top is not None:
                            blocks.append((top, n, shown))
                            top = None
        except FileNotFoundError:
            pass  # one side deleted or renamed it
        except OSError:
            out.append(f"  {f}: could not look into it")
            continue
        if not blocks:
            out.append(f"  {f}: no conflict markers in it (one side deleted or renamed it, or it is not text)")
        for a, b, shown in blocks:
            out.append(f"  {f}, lines {a}-{b}:")
            if b - a + 1 > most_lines:
                shown = shown[:most_lines - 1] + [(None, f"... {b - a - most_lines + 2} more lines")]
            out += [f"    {'' if n is None else n:>5}  {x[:160]}" for n, x in shown]
    if len(files) > most_files:
        out.append(f"  and {len(files) - most_files} more file(s): {', '.join(files[most_files:])}")
    return "\n".join(out)


def conflict_advice(tid: str, base: str, files: list, places: str, error: str = "") -> str:
    """A failed merge: only unmerged files call for a worker to settle a conflict."""
    if not files:
        return (f"hansa: merging {tid} into {base} failed; nothing was merged.\n{error}\n"
                "Next: the owner fixes the Git error above (moves or commits any files in the way), "
                f"then hansa merge {tid} again. More: hansa help merge-check")
    # Git labels these HEAD and a commit id. Use the same base/task names in the legend and the excerpts.
    for marker, name in (("<<<<<<<", base), (">>>>>>>", tid)):
        places = re.sub(rf"(?m)^(\s*\d+  {marker}).*$", lambda m: f"{m[1]} {name}", places)
    where = (f" Where the two sides meet (<<<<<<< {base}, the base as it is now; >>>>>>> {tid}, the task):\n{places}\n" if places
             else f" ({error})\n" if error else "\n")
    return (f"hansa: {tid} conflicts with {base}; nothing was merged.{where}"
            f"Next: hansa retry {tid} --update \"<how to settle the conflict>\" (a worker continues from {tid}'s "
            f"branch with the current {base} merged into it, and settles the conflict by editing the files); "
            f"or, to redo the whole change: hansa retry {tid} --fresh \"<the same change on the current {base}>\". "
            "More: hansa help merge-check")


def update_branch(desk: Desk, wt: Path, tid: str, name: str, tip: str, message: str = "", ident=None) -> list:
    """For `hansa retry --update`: merge the base's current tip into the task's fresh branch. Merged at once
    when it merges cleanly; else aborted here and merged again just before the worker starts, after the
    lane's setup (UPDATE_SCRIPT). Returns the files that conflict."""
    try:
        check_head(desk, wt, f"task/{tid}")
        check_branch_ref(desk, wt, f"task/{tid}")
        check_no_operation(desk, wt)
        wgit(desk, wt, "merge", "--no-ff", "--no-verify", "-m", message or f"Merge {name} into task/{tid}", tip,
             env=ident)
        return []
    except GitFileChanged:
        raise
    except RuntimeError as e:
        files = conflicted_files(lambda *a: wgit(desk, wt, *a))
        if merge_in_progress(desk, wt):
            wgit(desk, wt, "merge", "--abort")
        if not files:
            raise RuntimeError(f"could not merge the current {name} into task/{tid}: {e}") from None
        return files


def prepare(desk: Desk, lane_name: str, lane: dict, meta: dict):
    """Put the lane's worktree on a fresh task branch. Returns (worktree, base sha).
    A follow-up made with --update gets the base's current tip merged into it (update_branch)."""
    repo = Path(lane["repo"])
    tid = meta["id"]
    desk.update(tid, repo=resolved(str(repo)) or str(repo))  # where its branch is, whatever the lane is later
    restart = meta.get("restart") if meta.get("kind") != "verify" else None
    carrying = bool(restart and restart.get("source") == "earlier run's commit")
    updating = bool(meta.get("update") and meta.get("start_from") and not carrying)
    base = git("rev-parse", lane.get("base") or "main", cwd=repo) if updating or not meta.get("base") else meta["base"]
    start = restart["commit"] if carrying else meta.get("start_from") or base
    wt = desk.worktrees_dir / lane_name
    desk.update(tid, leftovers=ready_worktree(desk, repo, wt, tid, start) or None)
    branch = f"task/{tid}"
    if wgit(desk, wt, "branch", "--list", branch):
        # an earlier try of this task: keep its commits under another name
        n = len(meta.get("attempts", []))
        name, k = f"{branch}-try{n}", 2
        while wgit(desk, wt, "branch", "--list", name):  # a try that did not count (hold) kept one under it
            name, k = f"{branch}-try{n}-{k}", k + 1
        wgit(desk, wt, "branch", "-m", branch, name)
    wgit(desk, wt, "checkout", "-q", "-B", branch, start)
    removed = clear_repos_inside(desk, wt, "HEAD")  # git's checkout leaves a submodule start does not hold
    if removed:
        desk.event("repository_inside_removed", task=tid, worktree=str(wt), paths=removed[:20])
    if updating:
        desk.update(tid, update_conflicts=update_branch(
            desk, wt, tid, lane.get("base") or "main", base,
            update_message(lane, lane_name, tid, meta.get("title") or "", lane.get("base") or "main"),
            identity_env(lane)))
    desk.update(tid, run_start=restart if carrying else {
        "commit": wgit(desk, wt, "rev-parse", "HEAD"),
        "source": "earlier task's commit" if meta.get("start_from") else "base",
        "why": (restart or {}).get("why", "")})
    note_git_at_start(desk, wt, tid)
    return wt, base


# What a run's git was at its start, in its raw folder: what a blocked end (block) compares the end with
GIT_AT_START = "git-at-start.json"


def note_git_at_start(desk: Desk, wt: Path, tid: str) -> None:
    """Keep every ref of the lane's repository and the length of the worktree's HEAD log as the run starts, for
    _made_by_run; removed at the run's end (remove_sandbox_tmp)."""
    refs = {}
    for line in wgit(desk, wt, "for-each-ref", "--format=%(objectname) %(refname)").splitlines():
        sha, _, name = line.partition(" ")
        refs[name] = sha
    try:
        size = (own_git_folder(desk, wt) / "logs" / "HEAD").stat().st_size
    except OSError:
        size = 0
    try:
        write_json(desk.raw_dir(tid) / GIT_AT_START, {"refs": refs, "head_log": size})
    except OSError:  # then a blocked end clears only what HEAD and the task's branches hold, as before
        (desk.state_dir / "runs" / tid / GIT_AT_START).unlink(missing_ok=True)
