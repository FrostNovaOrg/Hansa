# Changelog

Up to 0.4 this project was called Bellhop, and its command was `bellhop`. The
entries for those versions keep the names of their time. Commits up to 9 October 2026 carry the licence of their time, the AGPL-3.0-or-later with a commercial licence; from then until 3 November 2026, the Apache License 2.0; since then, the MIT License.

## 0.5.0a1 — alpha, unreleased

Hansa is a rewrite: one directory holds a desk, with a command line for the coordinator,
a web page for the principal (the person directing the work), and task workers. MIT License.

Upgrading needs a few things done:

- A desk's server started before the upgrade takes only its own page key and cannot be shown from another
  desk's page until it is started again (stop it, then `hansa up`); until then `hansa web` prints the
  desk's own key and says so. A sign-in proxy that puts a desk's page key into the `Authorization` header
  keeps working; put the account key there instead to get the desk menu
  ([Opening the page and its token](docs/desk.md#opening-the-page-and-its-token),
  [Opening the page from outside the machine](docs/desk.md#opening-the-page-from-outside-the-machine)).
- `hansa up` starts a recorded claude only when it is the one its shell finds, the one at `~/.local/bin/claude`,
  or hansa's own Codex adapter inside a hansa installation. A desk whose server was started with `HANSA_CLAUDE`
  naming a copy of the adapter kept elsewhere must point it at the shipped one, or better change the provider
  to the kind Codex, and start `hansa serve` again before the next `hansa up`
  ([Codex](docs/codex.md#desks-set-up-the-old-way), [the desk guide](docs/desk.md#starting-the-server-and-the-coordinator-again)).
- A desk that was moved, copied or restored to a folder that is not on the account's list of desks, or that is
  missing from the list (after `hansa desks --forget`, say), needs one `hansa serve` by hand in your own terminal
  before `hansa up` works there. That trusts the whole folder, so do it only if you know where the folder came
  from. A desk whose server this account started before is on the list already and needs nothing
  ([Bringing the desk to another machine](docs/desk.md#bringing-the-desk-to-another-machine)).
- A coordinator's session started before the upgrade keeps its old permission rules until `hansa coordinator`
  starts it again.
- A recorded command (one recorded with `hansa notify on`) that names no `--model` or `--effort` of its own now
  starts, when `hansa up` starts it, on the page's coordinator effort, and its model when the page's provider is a
  subscription on the session's own login, instead of Claude Code's default. To keep the old start, name `--model`
  and `--effort` in the command the session is started with and record it again with `hansa notify on`
  ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply)).
- A session `hansa up` started before the upgrade gets none of the page's coordinator model and effort until
  `hansa up` starts it again.
- A coordinator's session started before the upgrade runs the earlier mod until `hansa up` or `hansa coordinator`
  starts it again. Until then the page's helpers' settings reach only the three helper definitions, and logins are
  compared as before ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply)).
- The helpers' effort on the page now overrides an effort the Agent call names
  ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply)).
- On its first round after the upgrade, `hansa serve` repairs each older blocked task once: it writes hansa's fixed
  report again and checks the event log for its stopped processes' command lines and resume events
  ([When a provider's safety check stops a run](docs/tasks.md#when-a-providers-safety-check-stops-a-run)).
- Each start of `hansa coordinator` rewrites the allow rules in the desk's `.claude/settings.json` to hansa's own,
  keeping the earlier file in `.hansa/`; keep your own rules in `.claude/settings.local.json`.
- A lane whose setup writes or deletes a folder named `.claude`, `.codex` or `.agents` in the worktree is now
  refused there: run `hansa lane try L` once for each lane after upgrading.
- To get the tested version of srt, run `npm install -g @anthropic-ai/sandbox-runtime@0.0.83`.
  In a Linux lane, start [headless Chrome](docs/sandbox.md#headless-browsers) with `--no-sandbox`.
  This turns off Chrome's own sandbox. The lane's srt sandbox stays in place.
- Every tick that lets a release target go out without asking stops counting once: a tick now records where
  `git push` sends from the repository and, on a base with `release_files`, those files. The principal ticks
  each target again on the page. A release request still waiting from before the upgrade is void: ask again.
- Forbidden-word exceptions saved before this version count on no lane until the principal saves each again
  on the page.
- An alert command saved before this version that names a text file outside the desk's `secrets/` (its script,
  say) carries no one-time release codes until the principal saves it again on the page (Settings, Alerts);
  one that names no such file carries them as before. A command that names a file it writes itself
  (`tee -a FILE`) stops carrying codes after its first run: write such a log with `>>` instead.
- A verifier's verdict is read only from the final line of its answer: standing instructions or a provider
  that make a verifier write anything after its `VERDICT:` line now leave the verification without a verdict.
- `--file` (and `--file -`) takes at most 1 MiB.
- Release and watch commands run without `GIT_*` variables: settings such as `core.sshCommand` belong in the
  repository's config.
- A test bench built before this version, or for an earlier alpha of it, takes no hand-ins from workers until it
  is built again: `hansa bench off`, `hansa bench rebuild`, `hansa bench selftest`, then `hansa bench on`. While
  such a bench is on, `hansa status` ends with “bench: on, not in use: the recipe changed since the bench was built”
  and these commands ([The Linux test bench](docs/bench.md#the-linux-test-bench)).
- A desk folder that holds neither `lanes/` nor `.hansa/` (a backup that dropped empty folders, say) is no longer
  found as a desk: make an empty `lanes/` in it
  ([what makes a folder a desk](docs/desk.md#the-desk-files-keys-and-notes)).
- If you [back up a desk](docs/desk.md#backing-up-and-moving-a-desk) by listing files, add `.hansa/gaps.json`
  to the list. It holds notes added with `hansa gaps add` and their marks.

### Work that goes on where it stopped

- Each worker and verifier is told its total time limit and the local time it counts from; a run continued
  for work it left in the background is also told the minutes it has left, and its tokens are counted once.
- A worker or verifier stopped at its ceiling of time or of turns gets a few more minutes to write its report,
  so the work it did is described; a verification stopped that way can still give its verdict.
  The page shows when a run is writing its report.
- A follow-up made with `hansa retry` goes on in the earlier task's conversation when it runs on the same lane,
  provider and model, and a follow-up of a follow-up goes on too; each counts only its own tokens.
  When it cannot (an older Claude Code, a missing or too-long conversation), it starts a new one without
  failing or using a try. `hansa show` says whether it went on, and why not.
- `hansa verify` of a task verified before goes on in the earlier verification's conversation;
  verifying on another lane (`--lane L`) gives a fresh look. `hansa show` says which.
  After a verification on Codex or Antigravity, which cannot be continued, a new one on the same lane is given
  the end of the earlier report and judges each defect in it for itself
  ([A repeated verification](docs/tasks.md#a-repeated-verification)).
- A task or verification hansa starts again after a dropped connection, a kill by the system, a usage limit
  or a lost login carries on in its earlier conversation, told what happened.

### Tasks and workers

- A stray file in the desk's tasks folder, such as the .DS_Store macOS Finder leaves, no longer stops
  hansa's commands and server.
- `hansa serve` no longer rereads every unchanged task record each round, so a desk with many finished tasks
  keeps it less busy.
- `hansa retry` says when it stops an open verification of the task it replaces, names its lane, and gives
  the `hansa verify` command to ask again for the follow-up.
- Hand-edited lanes without limits stop at 200 turns, like new lanes.
- An interrupted notice that a verification was refused is delivered once, when the server restarts.
- `hansa cancel` says “restored to closed” for closed work; `hansa goal show` marks closed work `(closed)`.
- Uncommitted work keeps up to 600 characters of git's error.
- `hansa add` refuses an empty task, words beside `--file`, `--max-turns` under 1 and titles over one line or 200 characters.
- hansa checks and reads the same opened file for an attachment or task text, refuses a named pipe at once,
  and takes at most 1 MiB with `--file` (`--file -` included).
- Text workers choose (titles, file names, notes, errors) shows its control characters visibly in task views,
  status, gaps, changelog and release views; check, setup and error tails keep their punctuation as written,
  and changelog sentences keep a middle dot and quotes as written, for release notes.
  Previews and diagnostics show control characters visibly, and lane tries keep carriage-return progress readable.
- Task ids are `t` and digits; other spellings are refused unread. Commands on a replaced task name its last follow-up.
- `hansa retry` keeps the turn ceiling and refuses, without `--fresh`, a change holding a known key.
- `hansa add` and `hansa retry` warn right after queuing if the task text or retry note contains a word
  the principal keeps from going out.
- `hansa show` marks a requested cancel, lists a task's options and each try's start, and identifies runs
  that used no try.
  Worker reports with invalid UTF-8 still display in `hansa show` and on the task page.
- Pictures a worker or verifier saves for you stay with the task after the run ends.
  `hansa show` lists the pictures and where to find them.
- A finished verification's next step fits its verdict; `hansa wait` gives the verdict.
- `hansa ask` alone lists open to-dos in full; `--closed` lists closed ones with outcomes.
- `hansa goal reopen` and `hansa goal tie`; `goal done` lists open work; `goal show` lists newest first.
- `hansa diff --new` on an updated follow-up leaves out the base's changes; a removed lane's task still shows.
- `hansa notes archive` moves only a whole-matching heading and loses nothing when two run at once.
- `hansa lane brief L none` empties standing instructions; a re-added lane no longer takes over old ones.
  `hansa lane add NEW --like OLD` says when it copied OLD's standing instructions, with the command that shows them.
- A new desk whose first task came from a session no longer reports an earlier coordinator.
- `hansa coordinator` removes an unedited card copy left by `hansa notify on` and names an edited one.
- `hansa retry --model` changes a follow-up's model for Claude subscription providers.
- Follow-ups skip providers that refused earlier rounds without using tries; if all refused, they run in lane order. `hansa show` names those skipped.
- Lane provider lists accept spaces after commas and reject duplicates.
- Queue work on lanes, each with its own git worktree, providers, instructions and limits.
  Several lanes can work at once; the coordinator sets concurrency and decides what to merge.
  Workers change files and report; hansa commits their work and cleans up processes.
  Workers try changes as their user would and report what a page or command showed before and after.
  They leave alone what the task says to leave.
  Their reports say first what they left out, did only in part or did another way than asked, and why.
  Leftover processes are also found by their working folder and stopped before the commit and check.
- Workers are told to leave pictures of changes people see, at desktop and phone widths and with one per language.
  Verifiers list what the task asked for before they run anything, name what the worker's report leaves out,
  and end their reports by saying what they did not look at.
- A worker that finds the task itself wrong (it misstates the code, contradicts itself, or would lose data or break
  what works) leaves that part unbuilt and puts what it found and proposes on a `Question:` line of its report.
  The post to the coordinator, `hansa status` and `hansa wait` then say that the task asks a question, and
  `hansa show` gives the `hansa retry` command that sends the answer back. Such a task is not verified by itself;
  the command keeps the verification options it was queued with
  ([how a worker reports](docs/tasks.md#time-limits-and-work-left-running-in-the-background)).
- Workers and verifiers have auto memory off, whatever repository settings say; their CLAUDE.md still loads.
- Workers and verifiers can again start local subagents (not named, team or cloud ones) and keep their own
  checklist; when hansa cannot read a subagent type's definition exactly, subagents are off for that run.
- `hansa add --after T` queues work that starts only after T is merged into its lane's base.
  See [queuing after another task](docs/tasks.md#queuing-after-another-task).
- When hansa cannot inspect a process, its task keeps running and its lane stays taken.
- Retry with a note, updating from the base or moving lanes on the same repository and base; findings carry over.
- Cancelling a follow-up before it starts restores the task it replaced, including its verification.
- Retrying a follow-up the machine kept from starting preserves the earlier work, report and standing verification report.
- Closed and cancelled tasks can be replaced only once; another retry points to their follow-up.
- `hansa close ID` also puts away failed tasks and verifications, keeping why they failed in `hansa show`.
  Status lists only failures not closed, shows how many more there are and gives `failed_count` in JSON;
  goals no longer count closed failed work as failed.
- Once a prerequisite is merged, later follow-ups do not hold tasks queued with `--after`.
- Follow-ups of merged work count as new work in goals; the merged task keeps its releases and evidence.
- Request verification by another worker, optionally on another lane or model. `add --verify`
  and `retry --verify` queue it after a passing check, or with no check, for completed work
  with changes, unless its worker asks a question. “Holds, with notes” permits merging; saved notes can be
  tracked as known gaps. `hansa gaps` gives each unmarked note its marking command.
  Notes under a plain `Notes:` line are split into separate [known gaps](docs/tasks.md#merging-the-merge-check-and-conflicts).
- `hansa gaps mark ID queued T` links a verification note to the task fixing it. The Known gaps tab links to T.
  Hansa follows retries and marks the note fixed when the fix merges. Closing or cancelling the fix without
  a retry puts the note back on the unmarked list.
- With `hansa gaps add "<what and where>" "<why it can wait>"` the coordinator can record a defect it found.
  The note starts marked `later` and shows who added it. When any notes are marked `later`, `hansa gaps`
  ends with their count and the date of the oldest.
- A verifier or follow-up worker gets earlier workers' reports as quotes between marked lines, and a verifier
  gets hansa's instructions on how to end after the report.
- Session notifications bring results to the coordinator. `hansa ask` keeps the principal's to-dos;
  answers happen in conversation and the coordinator records the outcome. `hansa wait` waits
  for tasks only. See [task handling](docs/tasks.md).
  `hansa notify on` returns only when its follower is ready to hear new events.
  Lines refused by the coordinator's session are posted once it accepts again.
  Continued refusals alert the principal.
  When API errors keep ending turns, hansa reposts unhandled work and alerts after 30 minutes by default,
  or at once for errors only the principal can fix; after an alert, a normal turn sends a recovery notice.
  Server startup writes missing events for saved task ends even after a long stop, without writing any twice.
- Posts to the coordinator include queued or running tasks cancelled elsewhere and work closed elsewhere while waiting for review;
  titles with bytes that are not UTF-8 still work.
  Long posts keep the newest ten lines whole and summarize each earlier result.
  After a session's `/restart`, `hansa notify on` from that session restores posting and delivers what was missed.
  `hansa status` says a session's inbox is gone as soon as a failed post records it, and the coordinator alert
  gives the same `hansa notify on` step.
- Posts to the coordinator take a task's next step from hansa's own record, even when the task's recorded
  details span several lines. Posts to the coordinator and alerts to the principal quote and cap what workers
  and providers wrote, and status shows a provider's plan-upgrade message as a short quoted excerpt.
- Missing Claude Code, an unusable `HANSA_CLAUDE`, a missing repository folder or git failing to prepare a worktree
  holds tasks in the queue without using a try. Status gives the reason; tasks start by themselves once it is fixed.
  For a task that failed to start, `hansa show` says what to fix before retrying and omits empty model details.
- `hansa add --lane` refuses an unknown lane and names the desk's lanes. Queuing says why work cannot start now,
  including a pause or a disk or memory floor; with the server stopped, it gives the command to start it.
- Status, show and the page name a task's wait for a concurrency slot, with the occupied and allowed counts.
  While a lane's setup runs, status and show name it and its elapsed minutes instead of saying the model has not replied.
- `hansa wait` returns at once with no work to watch, a stopped server, or only queued tasks held by a pause
  or a disk or memory floor; it keeps waiting for running and merging work under those holds.
  A session that starts hearing hansa while the server is down gets that notice once, with the start command.
- A lane whose repository folder moved or was renamed gives the recovery commands in order: cancel or close its tasks,
  remove the lane, add it at the new folder and queue the tasks again. Lane removal moves an unreachable worktree aside
  within the desk (`--discard` deletes it); adding a lane sets aside a worktree left from another or unreachable repository
  so work starts fresh, saying when the other repository still needs `git worktree prune`. Set the re-added lane's check
  and other settings again; it starts with defaults.
- `hansa goal` and `hansa decide` record the principal's goals and reasons for product choices.
  Tasks tie to goals.
  `hansa goal show` lists each goal's checks, verdicts, merges, releases and what is missing.
  `hansa cost --by goal` shows each goal's cost. See [goals and decisions](docs/tasks.md#goals-and-product-decisions).
- Repeat `--replaces D` on `hansa decide` to replace several decisions at once. The new decision keeps their
  shared goal. Give `--goal G` if their goals differ or only some have a goal.
- The code that runs workers, until now one file, `hansa/run.py`, is split by purpose into modules beside it, with
  no change of behaviour; `hansa.run` still offers every name it did. The [project map](docs/map/README.md) has a
  card for each.

### The sandbox

- The coordinator's session can neither read nor edit the account's state folder (the desk list and the
  account page key).
- Security: four fixes.
- Claude Code workers and verifiers keep private account and provider files closed to their file tools even under
  a lane's broad Read grants. They can start with thousands of past sessions and still read their own saved tool
  output.
- hansa refuses a worker's changes to `.claude`, `.codex` and `.agents` paths at any depth, leaving the work staged.
  A run loads only the project settings its starting commit holds, never ones an earlier run, check or setup left
  in the lane's folder; skills kept as a submodule stay, and `hansa show` says what was removed.
- A task that leaves a git repository inside its worktree, or adds or changes a submodule, fails with nothing
  committed, and hansa clears such repositories before the lane's next run.
- hansa commits exactly what a task's files hold, which is what the lane's check tested. A task whose git index
  holds other versions, hidden by skip-worktree or assume-unchanged marks, fails instead of committing them,
  and the next run clears those marks.
- Claude Code workers, verifiers and helpers use only the tools approved for them. In the coordinator's session
  only hansa's everyday commands run without asking you; those that change settings (`notify`, `lane add`,
  `lane remove`, `lane target`, `up`, `coordinator`) ask first. A coordinator started from a session cannot loosen
  its own permissions, hansa's internal commands answer only their own caller, and scout and reviewer run only
  commands that read, and none at all if their read-only check cannot run.
- The scout and reviewer check the whole shell command, including words after `#` and all arguments to
  `hansa notes` and `hansa gaps`. Their shell refuses `rg`, `file` and `diff`. In `find` and `hansa` commands,
  put patterns and braces in quotes and backslashes in single quotes.
- Workers and verifiers are kept from the account's shell startup files.
- Settings lists the places hansa always keeps from workers and marks which exist on this machine,
  beside the box for what else workers may not read.
- On macOS hansa no longer looks for Linuxbrew under `/home`, which made `hansa explain`, `hansa status` and
  settings checks slow and kept two system services busy.
- A lane's write list refuses lane repositories of other desks on the account's list.
- On Linux, leftover processes are stopped and listed by `hansa show` even when the kernel cut a process name
  inside a multi-byte character, which previously left the process running and logged a decoding error.
- hansa lists every leftover process it stops, even if the process's new parent removes its record
  just as hansa checks.
- Folders hansa makes for desks, new projects and the coordinator's mod are private whatever the umask.
  For an existing folder others can write in, hansa gives the `chmod go-w` fix.
- A desk is private to its account: `hansa init` and `hansa serve` make its folder and hansa's own files in it
  readable by that account only, as are the page's key and the account's list of desks, and the event log's lock
  is one no other account can open. A desk another account owns is used only when named with `--desk`.
- Worker commands run in an operating-system sandbox with lane-specific network hosts and write
  folders. Setup, checks and lane tries use srt; commands cannot fall back to running outside it.
  There they cannot change `.claude`, `.codex` or `.agents` settings: at any depth on macOS, and on Linux
  at the top of the worktree and wherever such a folder already exists.
- Runs cannot read the desk's private files, other runs' temporary folders or common credentials.
  Listed desks are kept apart; an unusable account desk list holds runs. The principal can add
  read restrictions; invalid rules stop new runs, while repository or PATH conflicts are reported.
- Lane caches stay separate from installed tools and shared configuration. Lane environment settings
  reach sandboxed commands, not hansa itself. Git metadata and protected paths are checked.
- A lane's write list refuses every lane's repository on the desk, folders inside it and folders above it, through links too.
  Runs leave out such entries saved earlier; adding a lane refuses a repository overlapping an existing write entry.
- Runs get private temporary storage; Linux lane commands normally use the desk's disk.
  Java and Maven receive temporary-directory and proxy settings; sandbox startup failures hold workers.
  See [the sandbox guide](docs/sandbox.md).
- The optional macOS [VM bench](docs/bench.md) is off by default; `hansa bench build` prepares a fixed Debian image.
  `hansa bench selftest` checks isolation and shutdown before `hansa bench on`; bench code upgrades need fresh acceptance.
  With the bench on, workers use `hansa bench run` for Linux, browser and terminal checks, with output and artifacts.
  Each hand-in starts fresh with only its own loopback, no downloads or host dependencies, and 4 GiB across
  `/work`, `/out`, `/tmp` and `/dev/shm`. Timeouts keep output and files; teardown finishes before commit.
  `hansa bench off` cancels hand-ins; failures leave task handling running. Valid artifacts return if others are rejected.
  `hansa bench status` explains holds; `hansa serve` prints a bench failure reason only when it changes.
- `hansa bench rebuild` keeps the downloaded system image and reuses a good copy from this machine's Lima cache
  when one is there, saving another 338 MB download. Each build checks the image against the recipe's SHA-512 checksum.
  The command reports a failed download in one plain sentence.
- If installing the guest goes wrong, `hansa bench rebuild` and `hansa bench status` name the step,
  say whether it failed, ran out of time or was killed, and show its last 20 lines.
  The installation may use whatever is left of the hour a build or rebuild has, instead of at most 15 minutes.
- Copying a worktree to the bench takes a second or two instead of most of a minute on a repository of 300 files.
- The bench reads a bounded number of requests from each worker (64 in an epoch, the limit reported once),
  scans up to 4,096 entries per poll, and lets runs that ended go on while a poll runs. A reset has its own
  120-second allowance, so a short request can time out and leave the bench to the next worker.

### Merging and checks

- `hansa ask "<what>" --holds --task T` keeps T and its retries from merging until the coordinator records
  the principal's answer with `hansa ask --close N "<outcome>"`. A hold can stop a merge even while its
  check runs. No flag overrides it.
- `hansa status` and `hansa show` distinguish to-dos holding a merge now from those that held an earlier
  attempt. For a current hold, `hansa show` and the completion post say how to record the principal's answer.
- After a check or merge stopped for a reason not the task's doing (a timeout, a failed setup, the owner's uncommitted
  changes, a forbidden word, a conflict), `hansa show` and the coordinator's post give steps that work.
- A merge git cannot make is shown as that, not as a failed merge check, and suggests `--update` only for a conflict.
- hansa's own merges, merge-check landings and fixed-release checkouts do not run the repository's git hooks;
  put such steps in the lane's setup or the release target's command.
  The git that sets aside what a lane's setup changed, and the merge `hansa retry --update` makes, do not run
  the repository's hooks or fsmonitor either, never look into submodules and never see the provider's key.
- `hansa git` on a lane does not show the contents of untracked files, leaves out repositories nested in task
  worktrees, still shows commit diffs in bare and checkout lanes, and hides the page's key and the release-code key.
- hansa reads git's refusals in any language and quotes paths in commands it prints.
- File names from git keep non-ASCII characters, spaces, quotes and backslashes in task records,
  release file matching and lists, text-only detection, word scans and conflict reports;
  `hansa show`, `hansa diff` and `hansa git` show them correctly.
- A task's check runs after its worker. A merge check tests the combined tree when the base has
  changes absent from the task, or a separate command is needed, with its own limit or check lane.
- A merge check waiting for a concurrency slot says so in status, show, the page and the merge reply,
  including when it uses the task's own lane.
- When git cannot commit a worker's work, the task fails with git's words and keeps the work under
  `refs/hansa/kept/ID`; `hansa show` gives the error and the command to read the work.
- `hansa show` names the stash holding worktree leftovers found before a task starts, the last task that ran there
  and commands to read the changes and new files.
- A verification whose scratch changes cannot be kept says so in `hansa show`, with git's words; its verdict stands.
- Merges queue per repository and base. Compatible merges can share a check; a failed batch
  is checked again individually in its original order.
- Lane copies omit release targets; merge lanes refuse target settings and releases and show how to remove old targets.
- `hansa merge --recheck` checks again; `--despite-check` can override a check failure.
  Stored keys and conflict markers always block merging. Configured release files require
  a holding verification, including “holds, with notes”.
- A file listed in `release_files` by any lane merging into the same repository and base needs a holding
  verification before a task from any of those lanes can merge a change to it. Changes to a lane's list are
  recorded and shown on the page; taking an entry out makes the principal's ticks on that base stop counting
  until they tick again. Moving a lane to another base or removing it records and reports when that takes release
  files off the base and stops the principal's ticks there; `hansa explain` gives the real reason each tick
  stopped counting.
  For a change to one of these files, including text files listed by a sibling lane, the next step in
  `hansa show` and posts names `hansa verify` while the change still needs verification. It offers a merge
  only once a verification holds.
- `hansa merge` refuses a follow-up of a task that did not hold until the follow-up's verification holds,
  unless you use `--despite-check`.
- The last definite verification verdict stands until another definite verdict replaces it.
  An `unsure`, cancelled or failed verification, or one without a verdict, does not clear it;
  `hansa show`, the page and goals show the standing verdict.
  When an earlier verification of the same task and commit came to the opposite verdict, they, `hansa status` and
  the post to the coordinator name it beside the later one.
- A verification's verdict is read only from the final line of the verifier's answer: a verdict quoted, listed
  or fenced earlier cannot stand in for it, text written after it leaves no verdict, and two different verdict
  lines in one answer read “unsure”.
- hansa reads a task's logs outside the desk's lock when it publishes them, keeps about 2 MiB from each end of
  a large log, and marks what it left out.
- Lane base changes refuse running or merging tasks and finished work waiting for review.
  A merge lane's base also stays fixed while a merge check runs on it.
  `hansa merge` refuses a base that no longer holds the task's starting commit, counts the extra history
  and points to `hansa retry --fresh`; `--despite-check` cannot override this.
- After a task check failed or could not run, `hansa merge --recheck` reruns it before the merge check and stops at the first failure.
  Identical commands run once; `hansa show` names each check, whether it ran and its result.
- **Forbidden words support safe `re:` patterns.** Optional mailbox rules also check outgoing changes
  at merge and release. `hansa lane try` tests a lane without a worker.
- Push checks run on GitHub's Ubuntu machine for tests a sandbox cannot run, plus adapter and plugin
  checks. Pull requests run the full suite on Ubuntu; manual runs add macOS and its real sandbox
  runtime. See [contributing](CONTRIBUTING.md).
- GitHub's checks run the documentation tests; their time limit is 110 minutes. They run the suite with
  `tests/run_parallel.py` over 3 worker processes, list the 15 slowest tests and still run every suite the runner
  runs by default.
- Tests that need to read the process list skip at once, with the reason, in a sandbox that hides it, and fail
  on CI, where `HANSA_TESTS_NEED_PROCESSES=1` is set.
- Running only some tests with `-k` no longer makes a later full load of the test suites, in the same process,
  see only those tests.
- `DeskTest` in `tests/test_hansa.py` now holds only tests of running work. The other tests live in one file per
  subject, such as `tests/test_release.py` and `tests/test_providers.py`, with shared support in `tests/kit.py`
  and `tests/desk_case.py`.

### Releases and alerts

- A waiting release request that can no longer go out (its base moved, or its command or push destination
  changed) says why and that it must be asked again, in `hansa release`, `hansa status` and `hansa explain lane`.
  The principal is no longer sent an alert or a new one-time code for it.
  `hansa status` gives the step for passing a live one-time code only for a request that can still go out.
  For a removed target or lane, the page's Chinese message names the command to set it up again.
- When the forbidden words are only in the release or watch command, `hansa release` offers taking them out
  or asking the principal as alternatives, in one sentence.
- Shortened alert batches keep each alert's next step when its start stays readable; short alerts use only the room they need, and alerts beyond what fits are counted with a pointer to `hansa status`.
- Settings history shows `changed (values withheld)` for the alert command; `hansa explain` omits its value. The principal still views and edits it on the page.
- `hansa release` says nothing is new only when it does not refuse, says a replaced code lapses only if it existed,
  and names the command holding a forbidden word. Its help covers several remotes and the watch command.
- A release refused for a forbidden word or a mailbox in commits going out no longer suggests a new task, which
  cannot help: it says to ask the principal to except the word's entry for the lane or remove it, or to add the
  address or its domain to the mailbox allowlist.
- A forbidden-word exception counts on a lane only while the lane keeps the repository and base branch it had
  when the exception was saved; after a change, and once for exceptions saved before this version,
  `hansa explain lane` and the Settings page show it as lapsed until it is saved again.
- `hansa release` errors say what to do, for `--fixed` on a request, a removed lane or target,
  and `release yes` without a release number, which counts no try.
- A Bark entry with an invalid saved encryption key says so, with the fix.
- Named targets have commands, time limits and optional dependencies on another target releasing
  the same commit. Requests show outgoing changes and direct commits, which can require approval.
- Release requests and lists show at most ten direct commits, their count and a command to see the full range.
  The instruction to wait for the principal follows the head; void, replaced and stopped requests take one line each.
  Outside-path warnings appear in lists and `--show` only while a request waits for approval.
- `hansa explain lane L` gives each target short lines for its command, approval and last successful release,
  with the latest request separately. `hansa lane target L` shows every target's approval tick;
  both commands and a release request say when a tick lapsed and why.
- When a target's tick for release without asking lapses, Settings shows a half-tick and the reason.
  Tick it again and save to approve the changed target. For a request the old tick approved, `hansa status`
  and the page say hansa will check the approval again before release.
- A release command's local `git push` destination is described as where it sends, without advice to move it into the repository.
- A release request and a tick for going out without asking record and show where `git push` sends (each
  remote's address, without user names or passwords) and stop counting when that changes. Release and watch
  commands run without `GIT_*` variables, so settings such as `core.sshCommand` belong in the repository's config.
- `hansa release` refuses an unknown target word even on a lane with only one target;
  name the target before a one-word note, or give a quoted note with spaces.
- A repeated release request names the waiting request it replaces and says its code no longer works.
  At the last release's commit, it first says there is nothing new and the release was asked to run again.
  It counts, lists and scans commits for its own target: from that target's last successful release when the
  command is the same, or against the branch its push goes to when hansa can tell which.
- A target's first release with several remotes counts, shows and scans every commit missing from at least one remote,
  including for fixed-checkout targets; the request and page show how many each remote lacks.
- Approve on the page or pass the one-time code from the principal's alert through the coordinator.
  A target ticked on the page may run without asking, including after merges settle; changes
  to commands, inputs or permissions invalidate approval. An automatic release held because its tick lapsed
  starts as soon as the outside file or push destination is put back as it was, as status already said,
  instead of waiting for a new merge or a settings change.
  Settings shows each target's last release time and outcome; missing descriptions prompt `--about` there and in `hansa lane target`.
- Release commands run outside the sandbox. Ordinary releases hold their repository; fixed-checkout
  targets let merges continue. Releases can be stopped; results return to the coordinator.
- After a push, a target's `--watch` command follows CI without holding other work and posts whether it passed.
  The [CI watch example](docs/releases.md#watching-ci-after-a-push) keeps waiting through network errors until the run ends.
  `--watch none` also removes the watch's time limit.
- `hansa release --show ID` shows a request and all retained release and watch output, keys removed, including output
  so far while running. Failed release lists and posts point to it for more; the whole log stays the principal's.
- `hansa release --stop ID` and Stop on the page also end a running watch, keeping the release done and recording
  who stopped the watch and why. A stopped watch stays stopped after a server restart and its log is trimmed like others;
  a stop after the command ended keeps its result. Release stops name the coordinator, the principal or a terminal command in words.
- Stop on the page has a short, tappable warning; its full explanation stays open across status refreshes.
- Release has its own row on the page, with the refusal reason and Refuse together on the next at every width.
- A malformed one-time code uses none of the principal's wrong-code tries, for either `hansa release yes` or `no`.
- Watch commands warn about forbidden words when saved and refuse releases containing them.
- The principal sets the alert command. Alerts are grouped and rate-limited; closed to-dos are omitted
  and failures shown. Low disk space holds new work until space recovers, with a floor scaled to
  the volume. See [releases and alerts](docs/releases.md).
- Long alert batches keep every alert's start, urgent ones first. Release alerts put the request, code and what to do
  before the target's description; requests that no longer wait are left out, while their results still go out.
- A successful alert-command run clears an earlier failure warning. A waiting release whose code-bearing alert failed
  says the code may not have arrived and points to the page; status also says to use the page when no waiting release has a live code.
- `hansa status` and the page's header say how many alerts the hourly limit holds and until when, leaving out answered requests
  and excluding test alerts from the held count.
- Recovery from low disk space, a lane's sandbox failure or a stuck server sends an all-clear with the trouble's
  start and end times. A sandbox failure alerts again after a passing try cleared the earlier hold, even for the same reason.
- Alerts about no session hearing hansa count only work that still waits and no longer fire for a server starting again.
- A coordinator that handles a post and then stops on a permission dialog still alerts after the waiting time.
- Work waiting for review still alerts after a session or server restart, from whichever session watches it.
  A queued or running verification suspends that wait; the review status line appears only while the coordinator is idle.
- Finished work left waiting for review while the coordinator is idle gives one alert for the stretch, not one per task,
  naming how many tasks wait and the oldest. Another comes only once none over the minutes still waits (merged, closed,
  cancelled or sent back) and a task passes them again. See `hansa help alerts`.
- Alerts and status describe a failed request the principal typed as that request failing at its time, with advice to type it again.
  Login, billing and other errors only the principal can fix give that remedy first.
- After reposting work, an API-error alert waits for the turn it started to finish, or for the time allowed for it to start.
- Problem alerts give a next step the principal can take, including how to restore a session or ask for review;
  every coordinator API error has advice. Chinese alerts use Chinese throughout, quoting task titles and programs' own words
  and naming the provider or lanes concerned. `hansa explain` and the page also list alerts for failed turns and provider credit.
- Status shows the configured minutes for each coordinator alert, or that it is off.
- Alerts use English or Chinese, carry attention levels and keep the release's description.
  Push addresses and the alert command send independently.
  Save up to ten private push addresses on the page; paste an address to recognize its service, or choose it.
  Switch each on or off, send a test push and see its last result. A saved Bark key moves into the list.
  An old Bark setting with no key to move is cleared instead of reported.
  Use Bark (also self-hosted), ntfy, Gotify, PushDeer, Server酱, WeCom, DingTalk, Feishu/Lark,
  Telegram, Discord, Slack or a JSON webhook; bots support signing secrets. See [push services](docs/push-services.md).
  Choosing Bark for another service's address is refused, naming that service.
  Secret parts stay out of settings, events, status and the page and go only to their own service.
  They stay hidden through unreadable entries, saves cut short and address files saved by older versions.
  An unreadable entry does not stop the others from sending.
  Deleted Discord webhooks are named as such in `hansa status` and on the page.
  `hansa help push-services` explains setup.
- Discord and Slack mentions remain text and ping no users or channels; Slack alerts use plain text.
- Bark entries can encrypt alerts with the key set in the app and on the page, using AES-128, -192 or -256 in CBC mode.
  Bark's server and Apple see ciphertext; entries without a key send as before. The page and status mark encrypted entries,
  and test pushes explain key mismatches. English and Chinese guides cover setup and privacy.
- A Bark encryption key made invalid by a file edit sends nothing and carries no release code; the page and status
  say to set it again. Bark encryption examples may include links to other sites. Other services' tokens and signing
  secrets still work when their files contain extra blank lines.
- Encrypted Bark entries receive the same one-time release code as the alert command; other push entries ask for approval on the page.
  Code delivery status counts every eligible channel, and saved results omit service responses for pushes carrying codes.
  If making a code fails, the whole alert batch still goes out, asking for an answer on the page.
- One-time release codes go through the alert command only while the script it runs is unchanged since the
  command was saved on the page; after an edit, alerts come without a code until the command is saved again
  with the new button under Settings, Alerts.
- `hansa changelog` collects workers' release notes, missing notes and direct commits.
- With no earlier release or remote-tracking history, `hansa changelog` leaves out history from before hansa managed
  the repository, using the same cutoff as release requests.

### The web page

- The Source column on the Known gaps tab shows the verified task's title or who added the note.
- **One page for every desk of an account.** An account now has an account key (`account-web-token` beside
  the account's desk list), which every desk's server accepts beside its own page key. On a page opened
  with it, when the account lists two or more desks, the header counts the releases, to-dos and blocked
  tasks waiting for the principal on the other desks, and the desk's name opens a menu that goes to another
  desk's page at `/d/<id>/` on the same server, without entering the key again and without putting it in
  the address. The server passes reads and changes on to that desk's own server on the same machine with
  that desk's own key; what may be changed from outside the machine follows the target desk's own switch,
  and a server started with `--host outside:ADDRESS` stays read-only for every desk reached through it.
  A page opened with one desk's own key shows no menu and learns nothing of the other desks. A change whose
  answer did not come back complete is reported as possibly made (`no_reply`), not as failed
  ([Switching desks from one page](docs/desk.md#switching-desks-from-one-page),
  [Opening the page from outside the machine](docs/desk.md#opening-the-page-from-outside-the-machine),
  [API errors](docs/desk.md#api-errors)).
- `hansa web` prints the page's address with the account key, so one address opens all the account's desks
  (noting the header menu when the account lists two or more); it prints the desk's own key, and says why,
  when the account key cannot be used or the desk's server was started by an older hansa
  ([Opening the page and its token](docs/desk.md#opening-the-page-and-its-token)).
- The page's API refuses a request whose fields have the wrong type instead of answering a server error or
  taking the value as something else; a release answer or stop needs a whole-number `id`
  ([API errors](docs/desk.md#api-errors)).
- A refused name for a new provider is explained at the name field, which gets the focus; the name's rule
  is shown under the field before typing.
- A release whose check after the push still runs reads “sent · check after the push running”.
- Long words wrap in status pills. On a phone, Stop leads a release's row and the header shows the desk's name.
- The Failed panel counts every open failure and says how many it lists. The Chinese missing-srt warning names its PATH;
  the forbidden-words field names everything scanned; a session recorded with `hansa notify on` reads as a plain fact.
- Every tab offers **Reload** for an answer not from `hansa serve`; the English page no longer shows “undefined”
  for a task cancelled while queued. Notes shows subfolders.
- `hansa web` prints the page key after `#t=` so the address keeps it out of server and proxy logs; older `?t=` links still work.
- The page sends its origin's cookies for sign-in proxies; answers that are not from `hansa serve` show a notice with **Reload**.
- Settings and provider keys can be changed from outside this machine only after the principal enables **Allow changing settings from outside this machine** in **Settings → Lanes → General** from the machine's own address. Until then the page shows a notice and disables settings saves, key fields, alert and push tests, push address recognition, provider checks and top-up confirmations; only reading, answering or stopping releases, and pausing or resuming dispatch remain available.
- Opened from outside while that switch is off, Settings says so at the top of every section and locks its fields;
  their text stays readable and copyable. Visitors who come through a sign-in proxy are held to reading more reliably.
- [The desk guide](docs/desk.md#opening-the-page-from-outside-the-machine) explains sign-in proxy precautions and how either the browser or proxy supplies the page key.
- English and Chinese views show the pipeline, active lanes, waiting decisions and searchable tasks.
  Task details show each step, reports, checks and verification. Notes and known gaps are readable.
- The page shows pictures left by workers and verifiers in the task's details and at its verification step.
  Click a picture to enlarge it. Each of a goal's task chains shows how many pictures it has.
  On a phone, tap an opened picture to see it at its real size and scroll around it, and tap again to fit it;
  its Close and the picture counts are easier to press.
- The card for a release waiting for your answer names the tasks it sends out that have saved pictures.
  It shows how many pictures each task has. Click a count to open the pictures.
- On phones, Status tables scroll sideways inside their own boxes with readable columns; the page itself stays within the screen.
- Header tabs stay in one scrolling row; at phone width the mark stays visible and the desk name is hidden.
- The header links to Hansa's repository on GitHub.
- Name the desk on the page; alerts, push titles, the page, `hansa status`, `hansa desks` and the menu use it.
  Status, the desk list and the menu also show the folder.
- The Goals tab shows each goal's decisions, its work's checks, merges and releases, what is missing and its cost.
  See [goals on the page](docs/desk.md#status-work-and-cost-on-the-web-page). The tab has a Blocked column and names
  every release state in both languages; approved, starting, void and forbidden were shown untranslated in Chinese.
- Work and cost includes a work calendar, lane timeline, outcomes, token usage and CSV export.
  All attempts count; whole history includes identifiable coordinator and helper sessions, including
  recorded working folders outside the desk. Missing usage and unpriced models are explained.
- Settings group providers, coordinator, lanes, read restrictions, releases, alerts and prices.
  Lanes are read-only; dispatch controls are in Settings. Drafts survive tab changes and failed saves;
  concurrent settings changes are shown before another save.
- Remove refuses a provider used by the coordinator or a lane, explaining how to switch providers first.
- Save settings adds typed provider and price names even if Add has not been pressed.
- Mailbox allow-list lines are trimmed before saving.
- Blank rest minutes, coordinator-alert minutes and compaction thresholds use the defaults shown beside their fields.
- Saving settings refuses a bad coordinator model and an idle compaction threshold at or above the working one.
- A desk whose settings.json holds `null` for the coordinator's model or the helpers' model can save settings
  again: `null` counts as not set, like an empty value.
- **The coordinator's model and effort, changed on the page, reach the running session from its next turn**,
  without a restart: the effort always (a cleared effort waits for the next start), the model when the page's
  provider is the session's own or a subscription on the same login. A `--model` or `--effort` given at the start
  holds until the page changes. A provider on another endpoint or login, and **Compact while working at**, still
  wait for the next start
  ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply)).
- **One rule for when two logins are the same.** When the page's coordinator provider is a subscription, `hansa up`'s
  launcher, the coordinator's mod, `hansa status`, `hansa explain` and the page's note after a save all count its
  login as the session's own even when written differently: blank, `~/.claude` and the home folder's `.claude` in
  full (ignoring `.`, `..` and extra `/`s) count as one login, while a symbolic link to it does not. All of them
  agree whether a model change reaches the running session
  ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply)).
- The page's note after a save, `hansa status` and `hansa explain` say, for the coordinator's model, provider and
  effort, the helpers' model and effort and **Compact while working at**, when each reaches the desk's coordinator
  session: from its next turn, on each subagent's next request or next start, at its next start, or only once
  `hansa up` or `hansa coordinator` starts it again. The three agree for each kind of session
  ([Settings on the web page](docs/desk.md#settings-on-the-web-page)).
- Settings save errors use the page's field labels and selected language.
- Push addresses show the recognized service while typing. Bare Bark keys need at least eight characters;
  Bark and ntfy refuse each other's official addresses and name the service to choose.
- Saving a duplicate push address names the entry that already has it. Older duplicates leave unrelated settings saves
  working, and status names the entries sharing an address.
- When an address preview recognizes ntfy with a topic of at least eight characters, the page warns that hansa hides it wherever it appears
  and recommends a topic that is hard to guess.
- Push-service refusals show the service's code and what to check. Malformed addresses get a specific reason;
  save refusals on the Chinese page are in Chinese.
- Replacing a push address clears its old delivery result.
- Clear a saved extra secret while keeping the push address. Clearing a Bark encryption key first warns that later
  pushes will be unencrypted and carry no release codes; a blank replacement field still keeps the saved secret.
- A Bark encryption key field containing only spaces keeps the saved key.
- Editing a pasted Bark encryption example preserves its lines.
- “Send a test alert” reports every configured channel, and a failure in any channel makes the test fail.
- Emptying a coordinator-alert minutes box restores the default; saving says which default applies.
- `hansa explain history` and Settings show who changed each setting, when and old → new; filter by lane or provider. Keys stay hidden.
- New key history entries say set or cleared while keeping values hidden; the concepts guide explains the wording.
- The page is compressed and cached by the browser when unchanged.
  Polls stay small and back off on connection loss.
  Reconnecting keeps the last received status visible.
- Warnings stay together in the header until they clear.
- When the page cannot reach the server, it names `hansa serve`, offers `hansa up` and Retry, keeps the last status and recovers automatically.
- A missing or wrong page token shows only how to reopen the page and stops polling.
- Recent events describe everyday activity in sentences, with other records folded into one line.
- Recent events show work put away with `hansa close` as closed, rather than cancelled.
- Internal server failures return errors the page can show.
- Server error details are available only to authenticated requests.
- The Chinese page explains push-address refusals, including Bark's own reason, in Chinese.
- Status warnings, task failure and hold reasons, provider problems and checks, credit rests and release refusals and failures use the page's language; terminal text is unchanged.
  The Chinese page also translates the messages for runs that ended with an error or without an exit code.
- Chinese text consistently uses 基础分支, 后台, Hansa and 禁词, including in alerts; alert tags remain `[hansa]`.
- Each tab keeps its token in `sessionStorage` and sends `Authorization: Bearer` on API requests;
  changes also need `X-Hansa: 1`. The token is removed from the address; cookies do not authenticate requests.
  See [the desk guide](docs/desk.md).

### Providers and usage limits

- After a provider's key or connection changes, late worker results from the old key or connection update
  only the tasks that produced them.
  A key rejected during a resumed or continued run rests the provider even if the key was saved after the run
  first started.
- Provider rest messages use the saved rest kind to show the right remedy.
  For a subscription provider that does not know its model, the advice is to change only its model on the page.
  The page's waiting line gives the reason once and offers login or key advice only for login or key rests.
- A provider entry can name another entry under `connection` to use its endpoint, login or Codex setup and its key,
  with its own model and effort, so one connection serves several models. `hansa explain provider` shows whose
  connection an entry uses. See [the desk guide](docs/desk.md).
- On the page (**Settings, Providers**) a connection is filled in once and holds several models, each a row with
  its own name, effort, Ping and Remove, added with **Add a model**. To move a provider set up separately, remove it
  from its own card and add it as a model on the destination card.
- On **Settings, Providers**, a taken name now gets a message at the field where it was typed, replacing the full name rule. It says that a provider named NAME is already here, NAME is already a model of this card or the name is already used on this page. If the provider has its own card and no other models, the message also says to remove it there and add it here as a model.
- Saving settings refuses sign-in folders of providers of different kinds (a Codex home and an Antigravity home)
  that are the same folder or one inside the other, on the page in its language, so a run of one kind cannot
  read the other's sign-in. Two providers of one kind may still share a home.
- Entries on one connection (the same login as for shared usage rests) rest together when it is out of credit,
  loses its login or has its key rejected; one alert, or one line to the coordinator, names them all. A top-up,
  a good ping or a new key for the connection brings them all back. An unknown model still rests only its own entry.
  See [Tasks](docs/tasks.md).
- A provider resting because it does not know its configured model sends an urgent alert saying how to fix it.
- Rests recorded by older versions end by themselves once expired; a lane saved without a provider list does not hold dispatch.
- A successful `hansa ping` says which rest it ended (usage limit, lost login, unknown model) or that a credit rest stays.
- Expired Claude subscription logins say to log in again, then run `hansa ping`; lost Claude and Codex logins use no try.
- A successful `hansa ping` or page check clears shared usage rests across desks for the same configured model; another model frees only that provider.
- With no ready alternative for waiting work, `hansa serve` checks long usage rests with reset times every `cool_minutes`. Success ends the rest; another limit prevents checking the next rest. `hansa status` and `hansa explain provider` say which applies.
- Providers rejecting their configured model with 400 or 404 rest until a check passes or the principal changes their model or saves a key on the page. Tasks move on without a try; the coordinator hears once. Server errors remain outages.
- A run stopped by its provider's safety check ends `blocked`, with no retry, switch of model or provider,
  or continuation of the conversation. hansa sets what the run wrote aside where the coordinator's session
  and workers cannot read it, and opens a to-do for the principal. The coordinator tells you and holds the task
  until you decide what to do, then follows your decision. The task can be started again from scratch or closed.
  This covers Claude Code, Kimi's and DeepSeek's addresses and Codex. A Codex run the provider moves to another
  model stops the same way. Such a run keeps only checked pictures, in `.hansa/blocked/<id>/pictures/` (at most
  8 PNG, JPEG or WebP files of up to 2 MiB each, none holding a key), and its note counts what was left out.
- For a run stopped by its provider's safety check, its output and progress are hidden from `hansa status`,
  `hansa wait`, `hansa show`, `hansa diff`, `hansa git` and the page as soon as its result shows the stop, and while
  hansa sets it aside; while hansa finishes the block, `hansa cancel` refuses it, closing or retrying its parent
  leaves a verification for the principal, and the lane stays occupied. When writes fail at its end (a full disk,
  say), the run still ends `blocked`, with one to-do for the principal and hansa's fixed report; later rounds write
  what could not be written and quiet the stopped processes' command lines and resume events in the event log, while
  the task's note says what is still pending. Once a verification has ended `blocked`, closing, retrying or merging
  the task it checked records the verification as closed, and it leaves `hansa status` once its to-do is closed
  ([When a provider's safety check stops a run](docs/tasks.md#when-a-providers-safety-check-stops-a-run)).
- When a provider's safety check stops a run, hansa clears Git's cached `info/refs` and the reflogs of
  notes refs it rewrites, so they no longer name the stopped run.
- When a timed rest holds tasks, the coordinator hears once with the provider, reason, end time and waiting tasks; `hansa wait` shows the reason.
- Use Claude's login or compatible providers, with per-provider models, effort and ordered lane
  selection. Known keys are redacted from published text and logs.
  Saving a key removes it from earlier provider checks, keeping it out of their text in `hansa status` and
  `hansa explain provider`.
  Saving a key with a backslash or double quote also removes it from stored checks, task records and to-dos.
  Checks and rests remove keys saved while the check or run was in progress before storing their text.
  Checks remove known keys before cutting text to 200 characters.
- Wherever hansa hides keys, it also replaces signatures it recognises in signed links with `[redacted]`.
  This includes links with JSON or HTML escapes, encoded parameter names and one level of nested links.
  The page and `hansa release --show` hide signatures in older release logs without rewriting the files.
- **The helpers' model and effort on the page hold for every subagent of the coordinator's session** (under
  Settings, Coordinator): scout, reviewer and operator, and also general-purpose, Explore and forked subagents, in a
  session started by `hansa coordinator` or by `hansa up` from a recorded command. The effort applies from each
  subagent's next request after a save, even when the Agent call names another. The model applies when the Agent call
  names none (a model the call names stands, and a resumed subagent keeps its own; left blank, they use the
  coordinator's model). A blank helpers' effort keeps each helper's own shipped level (via its definition in
  `.claude/agents/`) and leaves other subagents as Claude Code starts them. When a save cannot rewrite the helper
  definitions in `.claude/agents/`, the note after it, `hansa status` and `hansa explain` say that the definitions
  wait for the next start, and why
  ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply),
  [Choosing models](docs/models.md#coordinator)).
- Usage limits requeue work and rest the provider until its reported reset, or a configured rest.
  Desks sharing a login share usage and credit rests; confirming a top-up clears shared credit rests.
- Connection failures hold the provider until a check answers, then resume tasks from safe saved
  commits. Repeated counted failures stop the task; a system-killed worker can restart once.
- `hansa ping` uses the server's recorded Claude program, including an adapter; checks use no tools.
- A `HANSA_CLAUDE` naming a missing or unrunnable file gives hansa's own one-line error in `hansa coordinator`,
  a failed `hansa ping` and provider Check, and a failed Claude Code row in `hansa doctor`, with the remedy.
  No other `claude` runs in its place; details are in the task guide.

### The terminal menu and `hansa doctor`

- Hansa now exits quietly with status 1 when a pipe reader closes early, except for `hansa serve`.
- When a run's sandbox cannot start, `hansa status` now points to `hansa doctor`.
- `hansa desks --json` rows without a problem gain `id` (the `/d/<id>/` of that desk) and `pass` (whether
  its page can be shown through another desk's server, and why not)
  ([Starting the server and the coordinator again](docs/desk.md#starting-the-server-and-the-coordinator-again)).
- A coordinator's session started by `hansa up` is now compacted when idle at the principal's setting.
  `hansa status` and the page identify those sessions, and `hansa status` gives the idle compaction threshold.
- Help and error messages give commands and states that work.
  `hansa close --help` explains when blocked work can be closed. `hansa release --help` names the changes
  that make a release check its outgoing commits again. When removing target `default` brings back an older
  saved release command, `hansa lane target` says so.
- `hansa status` and the page show running releases, checks after a push and `hansa lane try` with minutes run and limits; `hansa status --json` lists them in `at_work`. The coordinator's status line names them instead of `idle`.
- `hansa status` and the page's header show the coordinator's session at work, idle or waiting for an answer in its own window, and since when; `hansa status --json` gives `coordinator_session`.
- The installer's SSH line forwards both page ports. `hansa doctor` on macOS without Homebrew says where to get it,
  and names the guide by a full path or address. `hansa init --repo` on a missing folder notes that it made a new
  project there and how to undo that.
- The installer and `hansa doctor` warn when another hansa installation comes first on PATH and say how to fix it.
  On Linux, `hansa doctor` recommends ripgrep. `hansa doctor` takes an installation first on PATH that belongs to
  another listed desk as a note, not a failure, and for an unlisted symbolic link gives advice for the link.
- `hansa status` warns about out-of-date hansa command permissions in the desk's settings only when the latest
  recorded start is `hansa coordinator`'s, and says that starting `hansa coordinator` or `hansa up` after that
  session ends refreshes the file.
- Recording or restarting a session drops stale mod paths and repeated single-value allow pairs from its
  recorded command, so the command stays stable.
- `hansa init` that cannot make the desk says why and removes what it made; `hansa lane try` and `hansa web`
  say how to start a stopped server.
- `hansa explain lane|provider` names what made and last changed it and refuses unknown names;
  `hansa explain history` uses local time and lists each change once.
- `hansa cost` shows amounts under a cent as `<$0.01` and keeps `--since` on the local clock across daylight saving.
- `hansa status` and `hansa cost` show unpriced token counts instead of `$0.00`.
- Without a table price, Claude workers use Claude Code's recorded figure after provider renames or removal; coordinator usage needs table prices.
- `hansa init` and `hansa lane add` create a repository with an empty first commit for a new or empty project.
  A folder already holding files is refused, with the commands to commit them.
- `hansa init --repo` describes the lane it made and warns when it has no check, with the command to set one,
  as `hansa lane add` does.
- `hansa init` refuses a desk folder that already holds files and gives a command using a separate folder.
  It also refuses lane names that `hansa lane add` refuses. A desk inside a git repository is kept out of its commits,
  both at init and when adding that repository as a lane.
- In a terminal, `hansa` or `hansa up` outside a desk opens the desk menu: select desks to start,
  join a coordinator, open the page, pause dispatch or stop a server. `hansa desks` lists desk state;
  `hansa up --all` starts all listed desks, restoring recorded server and coordinator starts.
- Outside a desk without a terminal, `hansa up` starts nothing and lists the account's desks with
  `hansa --desk DIR up` and `hansa up --all`. Stopped-server notices to sessions outside the desk give the `--desk` form.
- `--desk` or `HANSA_DESK` naming a missing folder or one that is not a desk is refused before anything is written,
  pointing to `hansa init DIR` instead of treating it as an empty desk or printing a traceback.
- A second interactive `hansa coordinator` is refused with the running session's pid, name and tmux attach command
  when available. Runs with `-p`, help or version leave the interactive session's saved start alone.
- A failed `hansa serve` bind gives one line with host, port and the system's reason and keeps the last successful
  start for `hansa up`. Simultaneous `hansa up` calls wait for the first start, then report the server running.
- hansa no longer takes Claude Code's own folder, `~/.claude`, for a desk. `hansa up` therefore no longer refuses to
  start a desk whose recorded `PATH` names a folder in it.
- **`hansa up`, `hansa ping`, `hansa coordinator` and `hansa bench` (except `status` and `off`) start nothing on a
  desk this account does not know**: one that is neither on the account's list of desks nor has its own server
  running. The refusal gives the `hansa serve` command that makes the first start. A person runs it in a terminal,
  which trusts the whole folder, its settings and start records included; from a Claude Code session or a run
  hansa refuses it
  ([Starting the server and the coordinator again](docs/desk.md#starting-the-server-and-the-coordinator-again)).
- A desk named in another upper or lower case, or another Unicode form, counts as the same desk on the account's
  list where the file system says so.
- An `XDG_STATE_HOME` that is not a full path is ignored when hansa looks for the account's list of desks:
  the list is then the one under `~/.local/state`.
- From a Claude Code session or a run, hansa never takes a folder inside a desk as a desk of its own.
  `hansa up` starts only a hansa this account runs, and only the claude its shell finds, the one at
  `~/.local/bin/claude` or hansa's own Codex adapter; for any other claude it says to set `PATH` or `HANSA_CLAUDE`
  in that shell.
- `hansa up` starts a coordinator on a desk that never had one, including with tasks added from a shell.
  It resumes the coordinator's own conversation by session id, or starts a new one when none remains, and says which;
  older records still continue the folder's latest conversation until its id is recorded.
- A session `hansa up` starts from a recorded command (one recorded with `hansa notify on`) gets the page's
  coordinator model and effort by the rule `hansa coordinator`'s session follows. At its start, the page's
  `--effort`, and its `--model` when the page's provider is a subscription on the session's own login, go ahead of
  the recorded words that name none of their own, so a recorded `--model` or `--effort` still wins at the start;
  from then on the page's changes apply from the next turn. A provider on another login or an API endpoint is not
  sent: it applies once `hansa coordinator` starts the session on it. `hansa notify on` run inside such a session
  leaves the words the start added out of the record
  ([When the coordinator's settings apply](docs/desk.md#when-the-coordinators-settings-apply)).
- For a coordinator session in the Claude desktop app, `hansa up` replaces the tmux restart attempt with a message
  naming the app and telling you to reopen the session there. It still starts the desk's server, whatever `PATH`
  or program the app's session recorded.
- `hansa up`, Enter in the menu and the attach command `hansa coordinator` prints ignore a recorded tmux entry in a
  form hansa does not write. `hansa up` takes a start record that is not a JSON object as no record.
- `hansa up` brings sessions back under their recorded tmux names and in their folders even when these hold
  characters tmux treats specially, such as `#` or a final `;`. The tmux commands hansa prints work when pasted
  into zsh and name the exact session, not another whose name begins the same.
- When the coordinator fails to start, `hansa up` reports its last output and the command to run by hand;
  a failed resume also gives the command for a new conversation. Only starts ending within their first minute
  leave the pane's last screen on disk.
- `hansa desks` shows no page address for a desk never started, points to `hansa init` for an empty list
  and gives `hansa desks --forget PATH` for a desk whose folder is gone.
- Serving without an explicit port finds a free one the first time and remembers it. If that port is taken
  later, the page does not move to another one: hansa keeps running tasks and says once (with an alert, if alerts
  are set up) how to choose a port on purpose with `--port N`.
- `hansa serve --host` takes only this machine's own address; for another, write `outside:` before it, and the
  page there only shows. See [the desk guide](docs/desk.md#starting-the-server-and-the-coordinator-again).
  Hansa starts no second server when it cannot inspect the one holding the desk.
  A symbolic link to `bin/hansa` on PATH works. [Getting started](docs/getting-started.md) covers local and SSH use.
- `hansa doctor` checks tools, login and sandbox operation, with fixes, JSON output and English or Chinese.
- The installer and `hansa doctor` point Chinese readers to the Chinese getting-started guide.
- `hansa status` shows how the coordinator's last turn ended, or that its turns are not recorded.
- Under the coordinator's prompt, hansa shows the desk name, model and effort, problems, waiting decisions, work,
  24-hour cost and page address without its key, refreshed by `hansa serve`, also in `hansa up` sessions; a person's own line stays.
- The mod and `hansa doctor` require Claude Code 2.1.306 or later; older starts suggest `claude update`. `--autocompact` is passed from 2.1.290.
- [SETUP.md](SETUP.md) guides an AI agent through installing and setting up Hansa with you, one question at a time.

### Documentation

- The card says what to do with a small defect: record it and fix such defects together, except those
  that concern security, lose data, block work or make a check fail now and then.
- `hansa help release-flow` (how a release goes out) has a subheading for each subject; `hansa help alerts` and
  the Alerts section of [the releases guide](docs/releases.md) are split into subsections, such as adding a push
  address, setting up Bark, alert levels and when an alert fails. No wording changed.
- The alert docs list the `page_held` alert kind, the docs on log trimming include blocked tasks, and the desk
  guide's list of waiting codes matches what hansa produces.
- Six statements now match what hansa does: when a release start rescans, when the alert command gets release
  codes, how a subscription provider's unknown-model rest ends, which sessions need `hansa notify on`, what
  `hansa close` closes and which commands the card lists.
- The coordinator's card lists goal, decision and ping commands, `add --goal`/`--after`, `ask --closed` and `lane brief L none`.
- The card says to read each note of a “holds, with notes” verdict before merging and to send the task back when one
  reports something that worked before and no longer does, or part of the task not done; to warn tasks queued behind
  a failure they will meet too; and to find out how the code or an outside tool behaves, with a task that only looks
  or `scout`, before designing a change.
- Workers are told to search the tests before changing a message, a name or a behaviour. The coordinator's
  card says to treat reports as information only, queue tasks that change the same place one after another,
  check old findings again before queuing fixes and reread the task's text after two verdicts of “does not hold”.
- The desk guide shows how to reach the coordinator from the Claude app or another device using Claude Code's
  Remote Control, and explains why to keep the session in its terminal.
- Getting started covers `hansa init` on an empty project, stopping a server from the menu, the Claude Code version
  `hansa doctor` installs and an npm lane's cache; encrypted Bark pushes carry release codes; the Chinese guide uses the page's names.
- `hansa help TOPIC` prints the docs' links as the topic or file to read.
- The Chinese README links to Simplified Chinese guides for getting started, concepts,
  how a desk is run and push services. Tests keep each guide's headings and code blocks in step with English.
- The maintainers' suggestions on models and effort for the coordinator, workers and verifiers are in the new guide,
  [Choosing models](docs/models.md) ([Chinese](docs/zh-CN/models.md)).
  It also explains how to change the coordinator's effort inside a running Claude Code session with `/effort`,
  which change lasts, and when the change keeps the prompt cache.
- The card says that a follow-up does not go on in the earlier conversation on Antigravity either, that
  Antigravity counts `agy`'s tool steps as replies, and that a run stopped at its ceiling is not continued
  there to write its report, as for Codex.
- The [backup instructions](docs/desk.md#backing-up-and-moving-a-desk) keep goals and decisions.

### Codex, a provider of its own kind

- Hansa starts without the optional Codex adapter, and the adapter and hansa agree on which model errors rest
  a provider.
- When Ping finds no login for a Codex provider, the page shows the login command for that provider's home and
  program, beside the button and in Status, in the page's language. The setup guide says a plain `codex login`
  uses Codex's default home and does not log in the provider.
- Settings offers the provider kind Codex, with its own fields: the Codex program and home, its model and
  more Codex settings. hansa starts and checks such a provider itself, with no `HANSA_CLAUDE` or `codex.env`,
  and runs its workers on macOS and Linux. [Codex](docs/codex.md) covers setup; the
  [adapter's guide](contrib/codex/README.md) says what its sandbox protects on each system.
- A Codex installed the standard way, its program under the account's `~/.codex/packages`, can be used as it is.
  Only that folder is opened, read-only, and only to that provider's own runs; the login, settings and history
  in `~/.codex` stay closed. On macOS the repository's tests run this rule against the real sandbox, with a
  stand-in for the program; on Linux the settings handed to the sandbox are checked, and a run with the real
  sandbox and the real program has not been done yet.
- Choosing the kind Codex on the page fills in the program it finds and proposes a separate home, `~/codex-home`;
  the one step left is the login the page shows. A program found where it could not be saved is left out, with
  the reason, and saving refuses a program in a place kept from workers.
- Each Codex home is kept from every run but its own provider's and is listed among the folders kept from workers.
  `/`, the account's home and the folders above it, and a worker's worktree and the folders above it are refused as Codex homes.
- A Codex provider's rests name no key and give its login command; providers on one Codex home share rests across
  providers and desks. Command-line explanations and recovery advice match its settings and login.
- The Chinese page explains a refused Codex field in Chinese.
- To change a provider set up the old way, choose the kind Codex on the page, fill in the program and the home, and save;
  `hansa explain provider` and the page say so. Saving clears the provider's stored key, and a key typed before
  switching is dropped.
- The Codex dry run checks that nested settings folders are refused at commit.
- Checking a Codex provider keeps to the desk's list of what workers may not read.
- The optional Codex adapter no longer keeps run output files; `HANSA_CODEX_LOGS` is accepted and has no effect. After stopping older runs, remove their output from the former `logs/` folder or the folder that setting named.
- A ChatGPT plan without Codex is named as one to upgrade; it still rests until confirmed.
- Lost logins ask for `codex login`, then `hansa ping`. Workspaces out of credits and plans without Codex wait for a confirmed top-up or saved key.
- Codex tasks always show the worker's final report, with a note when it was shortened. Cancelled runs and runs
  stopped at their time ceiling keep their last message, turns and reported usage.
- `codex.env` accepts `export` lines; misspelt efforts and leftover example notes fail at startup.
- Previously working `codex.env` files with unknown `HANSA_CODEX_` keys now fail until those keys are removed.
- The adapter runs Codex workers inside srt, translates results and live progress for hansa and,
  on a desk set up the old way, passes other calls to Claude. [Adapter setup and limits](contrib/codex/README.md)
  covers its own login and configuration, provider errors, login access inside its sandbox and tool-rule limits.
- The adapter now runs the model set for its provider on the page; `HANSA_CODEX_MODEL` is only a fallback.
  Existing providers with placeholder model names must now name the Codex model.
- Codex runs disable memories and external agent memory import.

### Antigravity, a provider of its own kind

- Workers and verifiers can run on Google's Antigravity command line (`agy`), through a new optional adapter,
  as they can on Codex; the coordinator stays Claude Code. For now it runs on macOS only: on Linux hansa refuses
  to start it. [Antigravity](docs/antigravity.md) covers setup; the [adapter's guide](contrib/antigravity/README.md)
  lists what it needs and how its failures read.
- Settings offers the provider kind Antigravity, with the path of the `agy` program, a home folder kept for workers
  and a model; it has no address and no key. Sign it in once in a terminal with `HOME=<home> <program>`; the page
  and `hansa explain provider` give that command with your paths. Each Antigravity home is kept from every run
  but its own provider's.
- A lane that uses it needs `localhost` on its network list, because `agy` opens a local port. That lets the lane's
  commands reach every service listening on the machine's loopback, not only `agy`'s: give it a lane of its own.
- Its failures are handled as Codex's are: a lost sign-in rests the provider until you sign in again and
  `hansa ping` answers, without using a try; an unknown model rests it until its model is changed or a check
  passes; a used-up quota rests it until the reset time `agy` gives; a dropped connection or a server error queues
  the run again; a run stopped by the provider's safety filter ends `blocked` for you to decide. Providers on one
  Antigravity home share their rests.
- `hansa ping` checks such a provider without calling a model: it asks `agy` whether it is signed in, whether the
  model's quota has anything left and whether it knows the model.
- A follow-up, a repeated verification or a run started again after a cut-off begins a new conversation, and a run
  stopped at its lane's ceiling is not continued to write its report.

## 0.4.0 — 2026-09-17

- Bellhop bound acceptance to the packet a worker actually read, with upgrade recovery.
- Added verifier preflight checks, worker health alerts, quota handling and consistent exit codes.
- Supported concurrent lanes, defaulting to one worker.
- Tightened coordinator write gates and isolated the optional provider bridge.

## 0.3.0 — 2026-09-11

- Bellhop added provider adapters, model schedules, permission guards and sandbox profiles.
- Made dispatch, acceptance and closing resumable, with machine-readable receipts and verdicts.
- Ran verification in disposable copies.
- Checked merged trees before moving the base, and added lane recovery commands.
- Added guarded service wake-ups, a principal's brief and resumable release steps.

## 0.2.0

Bellhop became a Claude Code plugin with coordinator slash commands and helpers.

- Added a stdio MCP server and a watchdog that worked while a session was open.
- Added launchd and systemd installers for resident watchdog and sentinel services.
- Session hooks showed desk status and warned about pending work without a watchdog.

## 0.1.0

Bellhop's first release established the principal, coordinator and worker roles.

- A desk template and watchdog sent tasks to fresh workers in lane worktrees.
- Receipts, sampled acceptance and sentinel checks made completed work reviewable.
- Checksums protected scripts and frozen documents; a dry-run demo used stub workers.
