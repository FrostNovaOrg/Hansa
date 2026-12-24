# Workers and the sandbox

What workers and verifiers may touch, how hansa keeps git's folders and probes the
sandbox before a run, what a lane's write list, env, network list and allow list may hold, which paths
hansa refuses, and what hansa stops when a run ends. The [README](../README.md#what-keeps-it-safe) has the
short version.

## Tools and upgrades

For installation, Linux prerequisites and the first lane sandbox check, follow
[Getting started](getting-started.md#install-the-tools). This section records
the tool baseline and the checks for maintainers upgrading it.

The Python program uses the standard library. The tools it starts have their own
requirements; install them outside a worker's worktree and denied folders.
The CI baseline is explicit, so a fresh run selects the same direct tool releases:

| Tool | Baseline | Requirement |
|---|---|---|
| Node | 24.22.0 in CI | srt 0.0.83 requires 22.12.0 or newer, on hansa serve's PATH |
| srt (`@anthropic-ai/sandbox-runtime`) | 0.0.83 | Used for setups, checks and sandbox probes; real CI checks run on macOS on pushes to `main` and manually started workflows; pull requests use Ubuntu with stand-ins |
| Claude Code | 2.1.307 in CI | The coordinator plugin and its test kit require 2.1.306 or newer |
| Codex CLI (optional adapter) | 0.160.0 installation example | Worker runs on macOS and Linux; the adapter's automated suite uses fakes |
| Antigravity's `agy` (optional adapter) | 1.5.14, where the adapter was measured | Worker runs on macOS only; the adapter's automated suite uses fakes ([Antigravity](antigravity.md)) |

These are direct release selections, not a lock of the tools' transitive dependencies
or proof that every tool combination has been exercised. Check the installed package
version with `npm ls -g --depth=0` as well as `node --version` and `claude --version`;
the srt CLI's own version string may differ from its package version.
See [Headless browsers](#headless-browsers) for dated results.

Before a release, and when updating a tool, inspect its resolved dependency tree
(`npm ls -g --all`) and upstream release notes. To audit an npm installation, install
the same exact packages into a disposable directory with a package lock, then run
`npm audit` there; a global installation alone has no audit lockfile. Keep the output
with the release checks. Update dependencies through their owning tool, checking
compatibility before changing a dependency's major version. A direct version pin
does not freeze dependencies declared as ranges.

Change the installation examples and CI pins together, including the full action
commit IDs. Run `python3 tests/run_parallel.py`, which also runs `claude plugin
validate hansa/mod` and `claude plugin test hansa/mod` (check that those two did
not skip), then start the manual CI run for the real macOS
sandbox checks. Also check the real sandbox on Linux as an ordinary user: GitHub's
Ubuntu runners cannot run it with their default settings. Record tool versions,
platforms and skipped checks with the results. This baseline guards against
unreviewed tool changes; replace it after the replacement passes those checks.

## What workers and verifiers may touch

Workers (task and verification workers) change files in their worktree and
report, inside Claude Code's sandbox, which the operating system enforces: any
command, but files changed only in the worktree (and its temporary folder, made
for each run and removed when it ends, and the lane's write list, `hansa lane set L write ...`), no
reading of the desk's keys and state, the coordinator's notes (`notes/`) and
card (the desk's `CLAUDE.md`), of `.claude`, `CLAUDE.md` and `CLAUDE.local.md`
in the folder `hansa notify on` recorded for the coordinator's session (built
in; none when that folder is the desk, a lane's repository or in one, nor for
an entry the principal's list would refuse; gone for runs that start after
`hansa notify off` there or another folder is recorded), of any provider's Claude Code folder or
`~/.claude`, of the logins, keys, tokens, browsers' profiles, messages and
shell histories and shell startup files hansa knows under the account's home folder
(`HOME_SECRETS`, the shell names in the first entry of `HOME_STARTS`, and, for
macOS, `MAC_SECRETS` in `hansa/desk.py`: `~/.ssh`, `~/.aws`, Teleport, other
AI tools and Anthropic's own tool settings in `~/.config/anthropic`, cloud
tools, git and registry credentials, proxy clients' settings with their
server passwords or subscription links, password stores and keyrings, the
keychains, cookies, mail and messages under `~/Library`; Maven's master
password, `~/.m2/settings-security.xml`; a Codex provider's own runs may read its program folder
`~/.codex/packages`, read-only, when its program is installed there, but nothing else in `~/.codex`), or of
the folders and files the principal lists on the page (Settings, "workers may
not read": this machine's own folders of keys, and `~/.m2/settings.xml` or
`~/.gradle/gradle.properties` when they hold deploy credentials the project's
builds do not need: hansa leaves them readable, as they also hold the mirrors
and proxies a build may need; the coordinator may add to the list with `hansa
hide`, and only the principal removes an entry; Read is denied there to the
session `hansa coordinator` starts, not to one `hansa notify on` recorded; who else may not read them is
under [The principal](who-changes-what.md#the-principal). An entry that would stop
every worker is refused on saving, each with its reason: the home folder,
the desk, a lane's repository, a folder on the `PATH`, the system's programs
and libraries (`/usr/lib`, `/etc` and the like), hansa's own folder and its
output relay's file, Homebrew's `Cellar`, `opt` and `Caskroom` under
`/opt/homebrew` and `/usr/local` (on Linux also under
`/home/linuxbrew/.linuxbrew`), `~/.config`,
`~/.local`, `~/.cache` (and `~/Library` on macOS), the temporary folder, the
desk's worktrees folder or a lane's worktree, or a folder above any of them,
and `/dev` or anything in it; a file or folder inside one of the others,
such as one file in `~/.config` or one formula's folder in `Cellar`, may be
listed. A name with one of `()[]{}*?\`, in the entry or where its link
leads, cannot be written as a rule and is refused too. An entry on
"workers may not read" that hides the Python hansa runs with, or hansa's
folder, makes runs fail at the start check, and the message says which.
A list saved before, or a link changed since, that holds such an entry,
or any other the page would refuse now, stops every run: hansa starts no
worker, verifier or coordinator, fails each task it would
have started with the entry and the reason, and says it in
`hansa status` and at the top of the page, until the principal changes the
entry on the page (Settings). Only an entry that has come to close a lane's
repository, a worktree or a folder on the `PATH` is left out of runs
instead, as a contradiction the coordinator and the principal settle; while
it lasts, `hansa status` and the page say each time which entry it is and that
the folder is open to that lane's runs and every other), no network but the
lane's network list (`hansa lane set L network ...`), and no git command that
changes history. They do not commit: hansa commits each task's changes on its
own branch, and merges only what the coordinator merges. The lane's setup,
before the worker, and its check, after it, run in the same sandbox (with
`srt`): the lane's network and write lists hold for them too, so a setup that
downloads needs its registry on the network list. Setup, check, merge check and
`hansa lane try` keep `.claude`, `.codex`, `.agents` and `.mcp.json` read-only
at every depth on macOS, while Linux protects the top-level names even when
absent and the nested entries hansa finds when it prepares the command.

Runs inherit `HOME` from `hansa serve`. When it names another existing folder
by absolute path, the same list, including `.claude` and the shell startup
names, applies there too. Only the account's home has the Codex packages exception.

The shell startup names kept from workers and verifiers are `~/.bashrc`,
`~/.bash_profile`, `~/.bash_login`, `~/.bash_logout`, `~/.bash_aliases`,
`~/.profile`, `~/.zshrc`, `~/.zshenv`, `~/.zprofile`, `~/.zlogin`, `~/.zlogout`,
`~/.kshrc`, `~/.cshrc`, `~/.tcshrc`, `~/.login`, `~/.config/fish` and
`~/.oh-my-zsh`. Their file tools and sandboxed commands cannot read these paths.
This also applies to Codex workers and verifiers, and to a lane's setup, check
and merge check. These files add no exported variables to the run's shell;
zsh silently skips a startup file it cannot open, including `.zshenv` and,
for login commands, `.zprofile`. A missing startup path is left out of the
run's sandbox on both macOS and Linux, so no placeholder is made in the home
folder. The page still lists every name and whether it exists. The coordinator
keeps access to its shell startup files, including for correcting a `PATH` line.
Keep these paths closed while shell startup files can hold exported keys.

Of the desk itself a run reads only its own worktree (and a lane repository's git
folder inside the desk; on Linux, a lane command's own TMPDIR in `.hansa/tmp`):
not `settings.json`, `tasks/`, `lanes/`, `events.jsonl`, `asks.json` or other
lanes' worktrees. Of the runs' temporary folders (`hansa-*` in `/tmp` and the
system's temporary folder) it reads only its own. On Linux srt expands that
pattern when it wraps a command, so a folder made afterwards stays readable to it.

Claude Code's `Read`, `Grep` and `Glob` use Read permission rules made from the
sandbox's denied paths. These include the account's desk-list folder, the
built-in home paths and the providers' Claude Code, Codex and Antigravity folders. The deny
rules win over a lane's Read grants. The desk fence uses the entries known at
launch, so later entries and other temporary folders made during the run may be
visible to the file tools.

Claude Code saves oversized tool results under
`projects/<project>/<session>/tool-results/` in its own config folder. Read can
open those results. Hansa denies the other top-level config entries present at
launch and uses fixed patterns for transcripts, memory and other project and
session state, so past sessions do not add rules.
When a lane grants Read on those paths, the file tools can also open other sessions'
`tool-results/`, project entries outside the deny patterns, and new top-level
entries in the config folder or beside a key provider's config folder in
`.hansa/` that have no other deny rule.
The Bash sandbox still keeps the config folder closed. If a provider home
contains the worktree or the run's temporary folder, the file tools keep both
locations readable by closing their neighbors. In the Bash sandbox, an
enclosing denial takes the worktree out of the read exceptions, and the run's
temporary folder gets its own exception.

Nor does a run read the other desks on the account's list of desks (the one
`hansa up` reads, `desks.json`; see [desk.md](desk.md)), or the account's state
folder (which holds `desks.json` and the account page key `account-web-token`):
each other listed desk is hidden whole, as given on the
list, with its links resolved and, on macOS, without `/private` in front, from
the workers' commands and Read tool, the setup and the check. If `settings.json`
or `tasks/` goes missing, the same fences apply while `secrets/` or `.hansa/`
remains, or while hansa cannot read the folder to check. A desk whose
folder is gone, one not on the list, or this desk is left alone; so is one
inside this desk, which this desk's own fence covers. The coordinator's session
is denied Read and Edit on each listed desk's `secrets/` and `.hansa/`, and
Read and Edit on the account's state folder too.

A listed desk whose folder holds this desk, or one of its lanes' repositories,
cannot be hidden whole: instead each file and folder hansa keeps there
(`settings.json`, `secrets/`, `lanes/`, `tasks/`, `worktrees/`, `notes/`,
`events.jsonl`, `asks.json`, `PAUSED`, `statusline.json`, `.hansa/`, `CLAUDE.md`) that holds
neither is hidden from the runs, and the coordinator's session is denied Read
and Edit on each. What holds this desk or the repository, and the rest of that
folder, stays as it was. `hansa init` warns, naming the other desk, when it
makes a desk inside a listed desk; it refuses a folder that holds one, as it
refuses any folder that holds something.

A list that is missing, or holds `[]`, hides nothing, and runs start. One that
is there but cannot be used (no permission, a folder in its place, another read
error, an empty file, text that is not JSON, JSON that is not a list, a link
that leads nowhere) starts no run, as hansa cannot tell which desks to hide: queued tasks wait,
`hansa status` says why under `STOPPED:` and `hansa show` of a queued task
under `waits:`, each naming the file, and runs start again by themselves once
it is fixed.

A write-list entry that hansa would now refuse when a run starts (one saved before that refusal
was there, or one whose link has since been pointed elsewhere) is left out of that run, and `hansa show`
says so ([A lane's write list and env](#a-lanes-write-list-and-env)).

Workers see their checkout's own CLAUDE.md and settings, and hansa's instructions: not the card,
and not the settings, plugins, hooks or MCP servers of the account they run as. Nor may they, a
verifier read the card or `notes/`. Claude Code's auto memory is off for every worker and verifier
run (and the provider check), whatever the repository's settings say, so no run is given what Claude
Code remembered of an earlier one; the repository's CLAUDE.md still loads. Each run starts a new
conversation, but for two cases: a follow-up may go on in the conversation of the task it follows up
([Going on in the earlier conversation](tasks.md#going-on-in-the-earlier-conversation)), and a repeated
verification of the same task in the earlier verification's ([A repeated verification](tasks.md#a-repeated-verification)).

Hansa gives each Claude Code worker an explicit list of built-in tools with `--tools`.
The worker gets `Read`, `Glob`, `Grep`, `Edit`, `Write`, `NotebookEdit`, sandboxed
`Bash`, a checklist of its own (`TodoWrite`) and local subagents (`Agent`). Bench commands
run through Bash.

**Workers keep their checklist with `TodoWrite`, not the task tools, on Claude Code 2.1.329.**
`TaskCreate`, `TaskGet`, `TaskList` and `TaskUpdate` normally use the current session's
list. Claude Code can select a shared list through `CLAUDE_CODE_TASK_LIST_ID`, and in
team mode `TaskUpdate` can send an assignment to a teammate. Hansa starts workers
without inherited list or team variables. Claude Code can still apply those variables
from settings after launch, and managed settings take precedence over hansa's command-line
settings. Hansa therefore denies all four tools, and starts Claude Code workers with
`CLAUDE_CODE_ENABLE_TASKS=0`, so that Claude Code offers `TodoWrite` in their place: its
list is kept in the session's memory, takes no list name, and cannot be pointed at another
session's.

Workers can watch a running command with `Monitor` and stop a job with `TaskStop`
(`KillShell` in older versions). Hansa also allows `TaskOutput` and its older name
`BashOutput` on releases that provide them. Claude Code 2.1.329 delivers background
results as notifications. The worker's Monitor hook accepts the shell-command form, which uses Bash
permissions. Hansa drops blanket lane grants for Monitor. If managed policy disables
command hooks, Claude Code's own WebSocket permissions and the lane's network list
govern its WebSocket form.
The lane can also grant `WebSearch` and site-specific `WebFetch`. A lane permission can approve
the use of an available tool. Adding another built-in name to the lane cannot enable that tool.
Hansa denies the known session, team, scheduling, project and connector tools by name.
Claude Code's `Agent` can also deliver a prompt to a teammate or start a cloud session, so a
hook lets a worker's launch through only with `prompt`, `description`, `subagent_type`,
`model`, `effort` and `run_in_background`, and only for a subagent type whose definition holds
no more than `name`, `description`, `tools`, `disallowedTools`, `model`, `effort`, `color` and
`maxTurns`. Anything else (a name, a team, isolation, a field hansa does not know yet) is refused
before anything is sent, as is every launch when the hook cannot run, or when hansa cannot list
the agent definitions or read one's front matter exactly as Claude Code does (unindented, unquoted
keys, each once, and a plain name), since the type it defines is then unknown. A subagent has no tool
its worker lacks: the worker's list, its denies and this hook hold inside it too. A repository
that sets `disableAllHooks` does not turn the hook off, but the principal's managed settings
(`disableAllHooks`, `allowManagedHooksOnly`) do, and then every form of `Agent` is open. The hook
can go once Claude Code can be told to start local subagents only.
`Skill` can fork an agent and `ToolSearch` can reconnect to MCP servers. Workers can read
project skill instructions with `Read`.
Verifications, follow-ups, resumes and wrap-ups use the same list, including when a saved
command predates an upgrade. Newly introduced built-ins stay outside the list.
`hansa ping` uses an empty list.

The coordinator's `scout` and `reviewer` subagents get `Read` and `Bash`. A hook in
each definition checks that its Bash command only reads. If the hook's Python interpreter
is missing, Claude Code blocks the command.
`operator` also gets `Edit` and `Write`. All three exclude messaging, agent discovery and
the background-task tools Claude Code can add alongside Bash. Launch these helpers as ordinary
subagents, omitting `name` and `team_name`. The coordinator's agent-launch hook blocks named
or team launches of these three roles even without hansa's mod. Claude Code gives experimental
teammates mandatory messaging and shared task tools. If the principal disables all Claude Code
hooks and enables experimental teams, only ordinary subagent launches retain the restrictions.

## Headless browsers

Measured 2026-10-23, srt 0.0.77, as lane checks (`hansa lane try`):

- **Linux:** a lane's server and chrome-headless-shell ran together: a page on
  127.0.0.1 ran its script, gave a screenshot. The server needs no network-list
  entry (each sandbox has its own loopback). Its setup downloaded the
  browser into a write-list folder, its host on the list.
- **macOS:** chrome-headless-shell needs `--single-process` (else the sandbox
  refuses the Mach service it registers), then opens `file://` pages, runs scripts,
  takes screenshots. Google Chrome fails even then: its profile needs a
  Unix socket. A local server needs [`localhost`](#a-lanes-network-list), opening
  the machine's loopback; srt cannot open one port.

Measured 2026-12-09 on Linux (Ubuntu 26.04, an ordinary user), srt 0.0.77 and
0.0.83 side by side, as direct `srt --settings FILE -- COMMAND` runs with no host
on the network list and one writable folder:

- Under srt 0.0.77, chrome-headless-shell (Chrome for Testing 156) opened a
  `file://` page, ran its script and took a screenshot, with and without
  `--no-sandbox`.
- Under srt 0.0.83 it did the same with `--no-sandbox`. Without the flag it did
  not start (`No usable sandbox!`).
- Since srt 0.0.80, a process inside the sandbox cannot create a user namespace
  (`unshare -U true` succeeded inside 0.0.77 and was refused inside 0.0.83), and
  the browser's own sandbox needs one. On Linux, start a browser in a lane with
  `--no-sandbox`: that turns off the browser's own layer, and srt's stays around
  it.
- Not measured on 0.0.83: a lane's local server together with the browser (the
  2026-10-23 Linux line above), and browsers on macOS.

Browser tests needing a local server can run on Linux lanes (measured on srt
0.0.77; from srt 0.0.80, start the browser with `--no-sandbox`), or workers on a
Mac can hand them in to the optional [Linux VM bench](bench.md) when enabled.
Without the bench, macOS lanes can test built pages as files.

## Git's folders

What each run may write in git's folders, and what hansa checks before it runs git in a worktree itself.

hansa never commits a worker's change to the repository's top-level `.gitconfig`, `.gitmodules`,
`.bashrc`, `.bash_profile`, `.zshrc`, `.zprofile`, `.profile`, `.ripgreprc`, `.mcp.json`, or to `.vscode`,
`.idea` and anything under them. It also refuses changes to `.claude`, `.codex` or `.agents` anywhere
in a path, including a file or link with that name. Names match whole path segments, without regard
to case: `sub/.Codex/config.toml` is protected too. These settings can make commands run when someone
later opens the project. The commit check applies on both systems, including where Linux's sandbox
lets a worker write a nested settings path on disk.

Adding, modifying, deleting, changing the mode of, or moving into or out of a protected path fails a
worker run's end, and stops `hansa lane remove --keep`; nothing is committed and the work stays staged.
The check reads git's index, including entries with no file on disk. Unchanged tracked settings are
allowed; untracked files that git ignores stay in the worktree and are not committed.
Except project settings: just before a worker or verifier starts, and again after the lane's setup,
hansa itself (lstat, no link followed, no git) removes any file, folder, link or pipe under `.claude`,
`.codex` or `.agents` (at any depth) or named `.mcp.json` that the run's start commit does not hold, and
puts back the ones it holds with other content, so the run loads exactly its commit's settings;
`hansa show` names what it removed, and a removal that fails stops the run before it starts.

Empty sandbox placeholders absent from the branch's tip are left out first. These include empty
regular files named exactly `.codex` or `.agents` at the worktree's top, even if already staged;
empty files at `sub/.codex` or under `.codex/` or `.agents/` are changes, not placeholders.
Content and mode matching the base merged by `retry --update` may be committed. To change a
protected path, the principal does it outside a task. This check must stay while workers can change
git's index or nested project settings and these paths can control commands.

### What each run may write there

Claude Code opens a worktree's whole shared git folder for writing, and on
Linux the sandbox (bubblewrap) keeps only paths that are there when a command
starts, takes no name patterns and cannot open a branch's folder beneath a
`refs/heads` it keeps, so a session that commits could make or move other
branches, the base among them. The coordinator runs outside the sandbox.
What each may write in git's folders: a worker (and a verifier) only its own
worktree's folder under `.git/worktrees/` (its `index`, say), not its `HEAD`,
logs, `commondir`, `gitdir` or `config.worktree`, nor what says a merge,
cherry-pick, revert or rebase is under way there (`MERGE_HEAD`, `MERGE_MODE`,
`CHERRY_PICK_HEAD`, `REVERT_HEAD`, `rebase-merge/`, `rebase-apply/`,
`sequencer/`): workers never merge, hansa does. The lane's setup and
check may write nothing of git's folders.
On Linux a worker's git denials hold for the names there when it starts (the
whole `refs/`, `logs/`, `objects/`, `hooks/` and `info/`, git's settings,
`packed-refs`, the worktree's `HEAD`, `commondir`, `gitdir` and
`config.worktree`, other worktrees' folders), not for the patterns that keep
what is made later in the shared folder and under `.git/worktrees/`, nor for
a `MERGE_HEAD` or the like that is not there when it starts (the sandbox would
put an empty file there, which git takes for a merge under way). What it
could make there reaches nothing outside the sandbox: git obeys a new
`commondir` or a worktree's folder only through the checks below, and hansa
commits nothing while a merge or the like it did not start is under way.

### Before hansa runs git in a worktree

Before hansa runs git in a worktree, it checks the worktree's `.git` file;
that the git folder it leads to still points back to the repository
(`commondir`) and to the worktree (`gitdir`) as git wrote them; that its
`config.worktree` is empty, as hansa makes it, and the shared folder's is as
hansa first saw it or empty; and that `extensions.worktreeConfig`, which makes
git obey those files, is not on where hansa first saw it off. When one was
changed, hansa runs no git there and keeps what it found; a `.git` file, a
`commondir`, `gitdir` or `config.worktree` it puts back as it was. Before it
commits, stashes or merges in a worktree, it also checks that the worktree's
`HEAD` names the branch it made for that run, that this branch's ref is a
plain commit id (or packed and not loose), never a link to another ref, and,
in a worker's or a verifier's worktree, that no merge, cherry-pick, revert or
rebase is under way but the merge of the base hansa itself made for `hansa
retry --update`; it puts back what it found or sets it aside, and the task
fails either way. hansa's commit at the end of a run is made from the index
with the branch's tip (and, after that merge, the base's tip it merged) for
parents, never from a `MERGE_HEAD` git would find there, and moves exactly
the run's branch from the old id to the new one (`git update-ref` with the
old id, without following a link). The old id is what the branch's ref file
(or `packed-refs`) holds, read as a plain file, and what the run left running
is stopped before hansa commits (and before the lane's check), so what hansa
finds can no longer change the ref; a leftover it cannot find (one never
observed below the run that cleared its markers and left the worktree)
still could. So if the ref changed all the same (a link made, another id), or
the branch does not end on the new commit with the old id as its parent, the
task fails, the ref is put back to the old id and the work is left staged.
hansa records the commit it made (or the tip it read) as the task's work, by
its id, and never reads the branch again through a link: it reads the ref
once more as a plain file when it has recorded it, and if it then holds
anything else the task fails ("changed after hansa committed"), the ref is put
back to the recorded commit and the work is kept. From then on `hansa
verify`, `hansa merge` (and its merge check), `hansa retry` and `hansa show`
use exactly that commit, never what the branch's name leads to: while the
branch does not hold it, merge, verify and retry refuse with a line saying
what it holds instead, and `hansa show` says so. In the lane's own checkout, a `commondir` in its `.git`
stops every hansa git command there until it is removed by hand; hansa does
not remove it. hansa's own git, in a worktree and in the lane's own checkout
(its merges, the landing of a checked merge, a fixed release's checkout), runs
with `core.fsmonitor` off, hooks from an empty folder and commit and tag
signing off, whatever a setting there says: the repository's git hooks never
run there. Put what such a hook did in the lane's setup or a release target's
command; git runs its hooks as usual in that command (a `pre-push` hook of
`git push`, say). The git that sets aside what a lane's setup changed, and the
one that merges the base in for `hansa retry --update`, run with these settings
too, never look into a submodule, and never see a provider's key.
A repository inside the worktree (one a worker made, anywhere below its top,
outside an ignored folder) is never looked into by hansa's git: at a run's end
the task fails, nothing is committed, and its error names up to five of them to
remove; before a run starts, and when a worktree is cleaned, hansa removes
them itself. Tasks do not change submodules: hansa's git never looks into one,
and a run that changes one fails the same way.
That empty folder, `hansa-no-hooks-*` in the temporary folder, is made once
by each hansa process that needs it and removed as the process exits. One a
process could not remove (it became another program, as `hansa coordinator`
becomes Claude Code, or was killed), and an empty `hansa-<uid>`, where hansa
makes the inbox of each session it posts to (a session's follower removes its
inbox, and the folder once no other inbox is in it, when the session ends),
`hansa serve` removes as it starts and each hour,
from the temporary folder and `/tmp`: only empty ones, the account's own,
left alone for an hour.

## The sandbox probe before a run

Before it starts a worker or a verifier, hansa serve probes
that run's sandbox: `srt` with the same filesystem and network settings
Claude Code is given, on `/usr/bin/true`, then a write of what git needs
open there: the worktree's own `index` (opened to append, nothing written)
and a new file in its own git folder; and a write of what must be
kept, to see that the deny patterns match at all: a new file at the top of
the shared git folder (`.hansa-try-kept`), a name next to the worktree's
own folder under `worktrees/` (what such a write makes is
removed again). On Linux, where srt drops every deny pattern and keeps only
paths there when a command starts, it writes only the worktree's own
`index` and git folder, and as what must be kept the shared `config` and
other worktrees' `HEAD` (opened to append); new names in the shared git
folder are left to hansa's checks before it runs git. It probes once for each set of
settings while it runs (a lane's tasks do not each pay for it; a restart
probes again). When srt refuses them, the run does not start: its task is held,
not failed and without using a try, and `hansa status` shows the lane as
unable to run, with srt's first line and the part of the settings it
refuses (the exact deny-write paths, the deny-write patterns, the deny-read
list, the write list or the network, each tried alone, or "the deny-write
patterns keep what git needs open" or "the deny-write patterns do not
keep" with the path; a sandbox that does not keep what it should runs no
one); the principal's
alert is told once for each lane and reason, and again, even for the same reason, after a passing try clears the
hold. Only what was refused is
held: a worker's or a verifier's refusal holds its workers and verifiers, and `hansa status` says
which. Held tasks start by themselves once a probe passes: after a fix,
restart `hansa serve`, which as it starts probes the sandbox of each held
lane again, clearing the hold when the probe passes and keeping it with the
new reason when it fails (a change of the settings probes again too). Without srt, or with an srt that cannot run at all, the
run starts as before, in Claude Code's own sandbox, which is set to fail
rather than run a command outside it (`failIfUnavailable`). Claude Code
carries its own copy of the sandbox library, which may differ from the srt
installed, so the probe is a guard, not proof: hansa also reads each run's
session record while it runs, and when a Bash result begins with
`sandbox-exec: ` (macOS) or `bwrap: ` (Linux) before any Bash call of the
run succeeded, it stops the run and holds its task the same way ("the
sandbox could not start: ..."), not counting it as a try. On Linux,
`bwrap: Can't create file at ...: Read-only file system` can mean that
Claude Code is older than hansa requires, and `hansa doctor` checks the
version. The deny patterns
write their character classes as ranges, `-` first (`[-0-9B-Zb-z._]` for
all but `a`): macOS refuses a sandbox with two or more classes that list
some sixty characters one by one, and a negated class cannot stand in,
since srt escapes its `^`. macOS's sandbox matches paths without regard to
case, so a letter left out of a class is left out in both cases, and it
reads a `-` just before `]` as a range up to the end of the character set,
so the `-` goes first. And it silently drops a class of more than 15
elements (a character or a range): the profile still applies, but the
class matches nothing. So a class that would hold more is split into
several patterns of at most 15 each. hansa's own names are
small letters, digits, `.`, `_` and `-`.

## A lane's write list and env

A lane's write list (`hansa lane set L write PATH ...`, full paths such as
`/Users/me/hansa-cache/shop-desk/a/pip` for lane `a` of a desk in
`/work/shop/desk`) is the folders its workers, setup and check may
write besides the worktree and their temporary folder: a build or test tool's
cache folders. A lane writes only folders of its own. The rule, in two lines:

- in the account's home folder and any separate `HOME` above, only a plain
  folder: no name between the home folder and the entry starts with a dot,
  and it is not inside `~/Library` or `~/Applications`. Such as
  `~/hansa-cache/<desk>/<lane>/<tool>` or `~/work/cache`;
- outside those folders, anywhere but where programs are installed and the
  folders on the `PATH`: a tools folder such as `/srv/x/tools/xdg-cache/pnpm`,
  another volume, `/tmp`.

Neither may name the desk's folder or another desk's on the account's list, or
a folder above one, nor a folder above the account's list file (`desks.json`)
or account page key (`account-web-token`), which would open them to the runs. `<desk>` in `~/hansa-cache/<desk>/<lane>/<tool>` is the
last two folders of the desk's path joined by `-`, such as `shop-desk`
for `/work/shop/desk` (just `desk` for `/desk`). Desks with the same last two
folders need distinct cache folders chosen by the coordinator. `hansa status`
warns, naming the folder and the other desk, when a
folder on this desk's write lists is, holds or is inside one on a write list
of another listed desk.

So none of the user's caches can be listed: not `~/.cache/pip`,
`~/Library/Caches/pip`, `~/.m2/repository`, `~/.gradle/caches`,
`~/.npm/_cacache`, `~/.cargo/registry` or any other hidden folder. They are
shared with what runs outside the sandbox (apps' updaters, corepack's node,
what brew installs from, the user's own builds), and shells, git and the
tools hansa runs read hidden files when they start, so a worker that wrote
there would change what runs outside the sandbox later. Give the lane a folder
of its own, such as `~/hansa-cache/<desk>/<lane>/<tool>`, list it, and point the tool
there with the lane's env. The well-known tool homes with plain names are
refused too, with what is inside them: `~/go` (Go's default GOPATH, whose
`pkg/mod` the user's own builds share), `~/sdk` (the Go versions Go
downloads), `~/miniconda3`, `~/anaconda3`, `~/miniforge3`, `~/mambaforge`,
`~/miniconda`, `~/anaconda`, `~/micromamba`. Those are the common ones, not a
complete list: hansa cannot see what the account's own shell, git or tools name
in plain folders of the home folder (a conda install, a git hooks folder, a
file its shell sources), so do not list such a folder.

Where programs are installed: the Homebrew prefixes (`/opt/homebrew`, on Linux
also `/home/linuxbrew/.linuxbrew`, and wherever `brew` is found), `/opt/local`, `/opt/X11`,
`/usr`, `/Applications`, `/Library`, `/nix`, `/snap`, `/var/lib`, and where
`claude`, `git`, `srt`, `node`, `tmux`, hansa and its python really live: each
one's install folder, what is inside it and the folders above it; for hansa,
the whole folder that holds its package and `bin/hansa`. The folders on the
`PATH` hansa runs with are refused with what is inside them and the folders
above them (`~/bin/git` with `~/bin` on the `PATH`): hansa would run a program
put there.

The other refusals hold on top: the home folder or above it, the desk, every
lane's repository on this desk or another desk on this account's list
(`hansa up`), a provider's Claude Code folder and
`~/.claude`, a login, key or history workers may not read (such as `~/.ssh` or
`~/.cargo/credentials`), what the principal lists on the page as not for
workers to read, a hidden folder at the top (`/.x`: such a folder can be
another name for the whole disk, as `/.vol`, `/.nofollow` and `/.resolve` are
on macOS), `/System`, `/dev`, `/proc`, `/sys` and `/etc`, and on macOS
`/Volumes` (a folder on another volume, such as `/Volumes/Build/cache`, can be
listed). So is a path with `( ) [ ] { } * ?` or a backslash in a name, a
look-alike of one of them (a name that NFKC-normalizes to one), or an
invisible character (a space other than the plain one too), which the sandbox
may read as a pattern or a person as another name. Each refusal says what it
would open. `hansa explain lane L` marks each entry a run would leave out,
with why. The coordinator tells the principal what it added and why.

No entry may be any lane's repository on this desk or another desk on this
account's list (`hansa up`), a folder inside it (including `.git` and
`.git/hooks`), or a folder above it, through links too:
hansa runs git in those repositories outside the sandbox, so a hook or a git
setting a worker put there would run outside it. `hansa lane set L write ...`
refuses the whole change and says why. `hansa lane add` refuses a repository
that is, holds or is inside an entry on a lane's write list, naming the lane
and the entry; remove that entry first. An entry saved before this check is
left out of the worker's, setup's and check's sandbox, with its reason
recorded on the task and marked by `hansa explain lane L`; the run goes on
with the entries that pass.

Hansa checks the lane repositories on listed desks when settings are saved
and again before a run. If hansa cannot read another listed desk's
`settings.json` as a UTF-8 JSON object, fix that file before saving settings;
runs leave out all write entries until it can be read.

Point a tool at the lane's folder with the lane's env (`hansa lane set L env
NAME=/Users/me/hansa-cache/shop-desk/L/TOOL`, and list that folder): pip
`PIP_CACHE_DIR`, npm `npm_config_cache` (env names may be in either case),
pnpm's store `npm_config_store_dir`, yarn `YARN_CACHE_FOLDER`, cargo
`CARGO_HOME`, go `GOMODCACHE` and `GOCACHE`, gradle `GRADLE_USER_HOME`, maven
`MAVEN_OPTS=-Dmaven.repo.local=...`, ccache `CCACHE_DIR`, uv `UV_CACHE_DIR`,
poetry `POETRY_CACHE_DIR`, pipenv `PIPENV_CACHE_DIR`, bun
`BUN_INSTALL_CACHE_DIR`, deno `DENO_DIR`, NuGet `NUGET_PACKAGES`, coursier
`COURSIER_CACHE`.

A lane's env reaches the lane's commands, which run in the sandbox (setup,
check, `hansa lane try` and the worker's Bash commands), not Claude
Code itself and not hansa's own programs: srt, the scripts around a setup or
check and their git, and Claude Code (with its git, shell, helpers and MCP
servers) get only `HOME`, `PATH`, `LANG`, `LC_ALL`, `USER`, `LOGNAME`, `SHELL`
and `TMPDIR` of `hansa serve`'s environment, plus what hansa sets, and
the worker's commands get the lane's env from a file hansa writes
(`CLAUDE_ENV_FILE`), readable by the desk's account alone (mode 0600). So a
lane's `PATH` does not find srt or node for hansa, and a setting meant for
Claude Code reaches it neither from a lane's env nor from the rest of
`hansa serve`'s environment.

As a second line, what any lane's env on the desk names is closed to workers,
as what hansa's own environment names is, so no worker writes where a lane's
commands look: a write entry is refused when it is, is inside, or is above a
folder on a lane's `PATH` or a full path in any other env value, this lane's
or another's. A cache variable (those above, and `XDG_CACHE_HOME`,
`XDG_DATA_HOME`, `XDG_STATE_HOME`) may point at the lane's own folder; put a
tool's bin folder on the `PATH` inside the check or setup command
(`PATH=$CARGO_HOME/bin:$PATH cargo test`), not in the lane's env. A lane's
`PATH` holds only full paths, none empty, and no env value names a place
inside the desk. The names that tell a loader, git, a shell or Claude Code
what to run are refused (any starting with `LD_`, `DYLD_`, `GIT_` or
`CLAUDE_`, and `NODE_OPTIONS`, `BASH_ENV`, `ENV`, `SHELL`, `ZDOTDIR`, `HOME`):
set such a thing inside the check or setup command, where it runs in the
sandbox. So are the names sh, bash or zsh keep for themselves (read-only or
special, such as `UID`, `EUID`, `PPID`, `SHELLOPTS`, `IFS`, `PWD` and zsh's
`path`, `keymaps` and `dis_aliases`; each one tried in sh, bash and zsh):
setting one would stop every command of the lane's workers. A saved env that
holds a name or value refused now (a `PATH` entry that is not a full path, a
value naming the desk or a place in it, a value that is not text) is not passed
on whole: a run leaves out each such variable, and `hansa show` lists each.

The locale (`LANG`, `LC_ALL`) of a lane's setup, check, merge check
and workers is that of whoever started hansa: `hansa serve`'s environment
(one started over ssh takes the client's), since nothing runs without it;
`hansa explain lane L` says which locale they get and where from (when serve
does not run, the locale of this shell, which a serve started here would
give). A lane whose results must not depend on who started hansa sets its own
(`hansa lane set L env ... LC_ALL=C.UTF-8`): tools such as `sort` and `comm`
order and compare by the locale, and some `sort -u` keep only one of
`acme-core` and `acmecore` under `en_US.UTF-8`.

## A lane's network list

A lane's network list (`hansa lane set L network HOST ...`, such as
`registry.npmjs.org`, `*.pypi.org` or `localhost`; `hansa lane add
--network`) is what its workers may reach during a task, and what its setup
and check may reach; by default it is empty, and nothing is reached. A setup
that installs dependencies needs its registry there, and a build that
downloads needs the hosts it downloads from. Add a host only when the lane's
work needs it, and the coordinator tells the principal what it added and why.
Claude Code's web tools are given on the allow list instead (below).

`localhost` on the list differs by system:

- **On macOS** workers' own local servers (a test that starts an HTTP server,
  say) need `localhost`, and it opens the machine's whole loopback: every
  service listening there, local proxies among them, which reach the internet
  whatever the list says. Workers' commands can also listen on any of the
  machine's IP addresses. Other machines on the network can reach services
  listening on a network-facing address unless a firewall stops them.
  srt uses one switch for binding, accepting connections, and connecting to
  loopback. List it only on a Mac whose loopback holds nothing a worker must
  not reach. A `hansa lane set` (or `hansa lane add`) that puts
  a local entry on the list (`localhost` or `127.0.0.1`, with or without a
  port) prints that warning with what listens on the
  loopback now, one line per server (and how many processes of other accounts
  it could not look at, which a worker can reach too).
  A lane with an [Antigravity](antigravity.md) provider needs `localhost` here, because `agy` opens a local
  port when it starts: give that provider a lane of its own.
- **On Linux** each sandbox has a loopback of its own: workers' own local
  servers need nothing on the list, and `localhost` adds nothing for them. It
  only lets a program told to use the sandbox's proxy for localhost reach the
  machine's loopback through it, so leave it off.

`hansa explain lane L` shows the list and says which of these holds on this
machine.

## A lane's allow list: commands and web tools

A lane's allowed commands go to its workers and verifiers alike: workers need no command
rule. The list is also where a lane gives Claude Code's web tools, which reach the network
from Claude Code's own process, outside the sandbox's network list: `WebFetch` only site by site, as
`WebFetch(domain:docs.python.org)` or `WebFetch(domain:*.python.org)` (a bare `WebFetch`, or one for every
site, is refused), and `WebSearch`, which sends search queries out of the machine. `WebFetch` takes public
site names only: an IP address in any form, `localhost` and the names meant for local or private networks
(`.local`, `.internal`, `.lan`, `.home.arpa`, `.test` and the like) are refused, and so is a wildcard over a
suffix others share (`*.co.uk`, `*.github.io`), as a wildcard opens every name under it. So are names with no
dot (`metadata`, which a resolver may complete) and the well-known names that come back as an address written
in them or as this machine (`nip.io`, `sslip.io`, `lvh.me`, `localtest.me` and the like, with every name under
them). Any listed name can still be pointed at any address, this machine included: list only sites known to be safe;
the principal sees every change. Each rule is one value, checked as Claude Code splits the list (on commas and
spaces outside parentheses, where every `)` closes them): one it would split into several, such as
`Bash(x),WebFetch` or `Bash(a(b),WebFetch,c)`, is refused. MCP tools are refused on the list. A change of the list is recorded, and `hansa explain lane L` shows the
web tools and their sites beside the network list. A rule saved before it was refused is left out of runs; the
page warns of it, names the coordinator's command that removes it, and saves the rest.

Inside the sandbox a worker or verifier needs no rule to run a command, but Claude Code still refuses a shell
`-c` it cannot check, such as `bash -c "..."` with a line that runs `rm` taken from a build script. Workers and
verifiers are told to write such a line to a script file in their temporary folder and run it with `sh`
(`sh <their temporary folder>/probe.sh`, in the words they are given), which runs in a lane with no allowed commands as in any other.

## Paths hansa refuses

`hansa init` and `hansa lane add --repo` make an empty first commit for a new or empty project; if it
already has files or staged entries, commit those yourself first. They also refuse a desk or repository
whose path holds a `)` followed later by a space or a comma
(`Work (2024) x/desk`): Claude Code would split the rules hansa writes for it, and a rule meant to close a
folder would leave it open. No run starts while such a rule would come out. Nor may the desk, the home folder
or a lane's repository or worktree have one of `[ ] * ? \` in its path (or where its links lead): the
sandbox's deny list and Claude Code's Read rules read those as a pattern, so a rule for `a[1]/desk/secrets`
would close `a1/desk/secrets` and leave the real folder open. `hansa init`, `hansa lane add`, `hansa serve`,
`hansa coordinator` and every run (worker, verifier, setup, check, merge check,
`hansa lane try`) refuse such a path and name it; move it. `{ }` match as themselves there.

## What hansa stops when a run ends

What hansa stops when a run ends (a worker, a verifier,
the lane's check after one, or a merge check): the run's process group; then each process
`hansa serve` recorded below the run while it ran, whatever its group,
environment or working folder (on each of its rounds, every few seconds, on
the task, so a restarted server still has the record), if it still runs and
is still the same process (its start time; a number since given to another
process is left alone). Nothing is recorded for a run whose own process number
no longer has the start time hansa saved for it, so a process that was given
that number later, and its group, are never taken for the run's; then each process that names one of the task's runs: the run's own marker,
`HANSA_RUN`, in its environment (made for each run and recorded on the task as
`run_marks`; `HANSA_TASK` alone finds nothing, since task ids repeat from desk to
desk and one account may run several desks), or one of the run's temporary folders
(the worker's; a setup's or check's, and its own folder on disk on Linux, kept on
the task as `run_folders`) in its arguments or as its TMPDIR. Finally, hansa
finds processes working in the worktree where the run that just ended ran,
or a folder inside it, that started since that run began and have no controlling
terminal. A lane check uses its own start time; a merge check uses its recorded
worktree and start time, including after a server restart. With a merge lane,
this is the merge lane's worktree, so the scan leaves alone a new task running
in the original task's lane. Without a merge lane, it is the task lane's
worktree. If the ended run's worktree or start time is missing, there is no
folder scan; hansa still uses the records and markers above. This folder
scan catches an unmarked process that detached between observations or while
the server was down; it is needed while runs can detach without being recorded.
It leaves alone a shell or editor with a controlling terminal, even with its
input and output redirected, and hansa's own processes (the server, the command
doing the cleanup and their descendants). These exclusions apply to the folder
scan; the existing records and markers still identify a run's own processes.
Hansa stops and lists each leftover once, before it commits and before the
lane's check, including when a restarted server finishes the run.

TERM first, KILL 5 seconds later to what still runs; `hansa show` lists what
was stopped, with its group or alone, and the event log has it. Once hansa has seen a process end, it is
listed, even when its new parent reaps it while hansa looks again. What can still
escape: a process started and moved out of every marker (`env -i`, another
folder, a session of its own) and out of the worktree between two rounds,
whose parent ended before the next round.
