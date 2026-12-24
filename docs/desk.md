# The desk: files, keys and notes

This reference covers the desk's [web page](#status-work-and-cost-on-the-web-page),
[settings](#settings-on-the-web-page), [files](#a-desks-files),
[backups and moves](#backing-up-and-moving-a-desk), and
[notifications to the coordinator](#hearing-from-hansa).

Without `--desk` or `HANSA_DESK`, hansa searches the current folder and then its
parents for a desk. It looks for a `settings.json` file, a `tasks/` directory
and at least one of the directories `lanes/` and `.hansa/`. Claude Code also
keeps `settings.json` and `tasks/` in `~/.claude`. The extra check keeps hansa
from taking that folder for a desk. A [restored desk](#backing-up-and-moving-a-desk)
still has `lanes/` even before hansa rebuilds `.hansa/`.
If hansa cannot check a folder (for example, a run's sandbox closes an
enclosing desk), it skips that folder and keeps searching. With no desk found,
commands that need one give the usual "no desk here" refusal.

A folder named with `--desk` or `HANSA_DESK` must meet the same requirements.
If the folder is missing or fails the check, a command that needs a desk exits
with a non-zero status before it reads or writes anything there. The refusal
names the folder, says whether it came from `--desk` or `HANSA_DESK`, and
points to `hansa init DIR` for a new desk. So a mistyped `--desk`
cannot queue work that no server will run. `hansa up` refuses the same way.
Commands that need no desk ignore the name: `hansa init`, `hansa desks`,
`hansa help`, `--version` and the menu. If the desk's `settings.json` is there
but cannot be read, commands refuse as
[Reading and restoring settings](#reading-and-restoring-settings) describes.

## Creating a desk and lanes

For `hansa init` and startup, follow
[Getting started](getting-started.md#create-and-start-the-desk).
With `--repo PATH`, `hansa init` and `hansa lane add` without `--like` make a
repository and an empty `Initial commit` when PATH is new or empty (a `.DS_Store`
is ignored). The project folder and each missing parent folder are made with
mode 0700, including under umask 0002; existing folders keep their modes.
If the nearest existing folder is inside a git checkout, the command refuses
without making anything, to avoid creating a nested repository by mistake.
An existing repository with no
commit gets the same first commit only when it holds just `.git` and has nothing
staged. Hansa never chooses files to put into git: a project with files must be
committed first; the refusal gives commands with its path filled in.
The commit uses the [lane's identity](who-changes-what.md#commit-messages-and-identity),
including `lane add --identity`, else the repository's own config, else hansa's.
The command prints the repository's path and branch. On Linux, `init --user`
creates it as that account.
When `init --repo PATH` creates a missing folder, it also says that PATH did not
exist and was made as a new project. If an existing repository was intended,
remove the new project folder and the desk, then rerun with the correct `--repo` path.

For these new or empty repositories, `--base` must be a valid branch name and
becomes the first commit's branch. Without it, git init chooses the branch, or
an existing empty repository keeps the branch HEAD names. Invalid bases and
other refusals are checked before any folders, repositories or desk files are
made. If creation itself fails, hansa stops and says what it made and what it
did not make; any partial repository or folders remain for you to inspect.

For a checkout that already has a commit, an explicit `--base` with either
command must resolve to a commit; this also applies to `hansa lane add L --like OTHER
--base BRANCH`. A missing base or a reference to a tree or file is refused
before desk files, lane settings or standing instructions are written, so a
base typo is caught before the first task. The refusal says how to list the
checkout's branches and retry. Existing tags and commit IDs remain accepted.
Without `--base`, the checkout's current branch is used, or `--like` copies
the other lane's base.

`hansa init` makes a new desk folder and its `tasks/`, `lanes/` (including
the initial lane), `.hansa/`, `notes/`, `secrets/` and `.claude/` folders
with mode 0700, including when the account's umask is 0002. New enclosing
folders are private too. With `--user`, root makes the desk folder 0700
before giving it to the account; enclosing folders root makes retain their
usual modes so the account can traverse them.
A desk folder that already existed (empty) is made 0700 as well; the folders
above it keep their modes. See [Other accounts on the machine](#other-accounts-on-the-machine).
With `--repo`, init then gives the lines `hansa lane add` gives of the lane it
made: `lane a added: REPO, base B, providers ...`, and that the lane has no
check, so its tasks are merged untested, with the `hansa lane set a check`
command that gives it one.

The desk's folder must be new or empty (a `.DS_Store` is ignored). `hansa init`
refuses one that holds anything (files, folders, links, or what an interrupted
init left) before anything is made, naming up to three of the entries and
giving a `hansa init` command with the desk in a folder of its own beside the
project (`~/shop-desk` for `~/shop`); so it never writes over a project's own
`CLAUDE.md` or `.claude/settings.json`. When it cannot make a folder or write a
file there (a file on the path, a folder this account may not write in), it says
so in one line naming the path and removes what it had made. A desk may lie inside a git
repository's work tree (the lane's or another), though a folder beside the
project is the better place: `hansa init`, and `hansa lane add --repo R` for a
desk inside R's work tree, write the desk's path into that repository's
`info/exclude` (never into a tracked `.gitignore`), so `git add` there takes none
of its settings, tasks, `secrets/` or `.hansa/`, and say so in one line. A line
already there, or a path git ignores already, is left as it is and not
mentioned. When the line cannot be written (the desk is the work tree's top
folder, say), the command warns that the desk's files must stay out of that
repository's commits. `--lane NAME` is judged by the same settings check as
`hansa lane add`, so a name it refuses (a capital, `_`, a space, a path) is
refused before anything is made.

### A lane's repository moved or renamed

`hansa lane set` cannot change a lane's `repo`. When the repository's folder is
moved or renamed, the lane's tasks wait (see [Task states](tasks.md#task-states)),
and `hansa lane`, `hansa explain lane L`, `hansa add --lane L` and, once one of
the lane's tasks has tried to start, `hansa status` say that the folder is gone, which folder it was, and the way out,
in order: cancel the lane's queued tasks and close those waiting for review
(`hansa cancel`, `hansa close`), then `hansa lane remove L`, then
`hansa lane add L --repo NEW_PATH`, then queue the tasks again. They do not carry
over: `hansa lane remove` refuses while the lane has queued tasks or tasks waiting
for review, and with the repository gone a review can only be closed, not merged.
The tasks queued again start in a fresh worktree.
The lane is added with the default settings, so set its `check`, `setup` and the
rest again, as `hansa explain lane L` showed them before the removal; its standing
instructions stay in `lanes/L/`.

`hansa lane remove L` cannot remove the worktree of a lane whose repository folder
is gone with `git worktree remove`, as there is no repository to run it in. It
moves the folder aside within the desk, to `worktrees/L-aside-DATE`, deleting
nothing in it, and says where; workers of other lanes cannot read it, as for any
other entry there. `--discard` deletes it instead. `--keep` does as the default
and says why: there is no repository to keep a branch in.

`hansa lane add L` finds a worktree left at `worktrees/L` (by an older version's
`hansa lane remove`, say) that is not a worktree of the lane's repository: one no
repository hansa can reach lists, one of another repository, or one whose `.git`
names the repository's old folder. It moves it aside the same way and says so in
one line, and the lane gets a fresh worktree. When the worktree was another
repository's and that repository is still there, the line adds that git there
still lists the worktree until `git worktree prune` is run in it; hansa leaves
that repository alone. When git in the lane's repository
still lists `worktrees/L` as a worktree whose folder is gone, `hansa lane add`
clears that record (`git worktree remove --force`), as `git worktree add` refuses
the folder otherwise.

Settings and JSON state files use UTF-8. Filename bytes that are not UTF-8,
as Linux permits, are stored as JSON escapes and restored when the file is
read. Ordinary Unicode text stays readable, and saved command lines keep
their original spelling.

## Opening the page from outside the machine

`hansa serve` defaults to loopback (`127.0.0.1`); keep it there. The supported way in is the [SSH tunnel](getting-started.md#work-over-ssh).
For a phone or a device without an SSH key, you may put a proxy that signs people in in front, with tools you choose and at your own responsibility.
Examples only: Teleport's application access; Cloudflare Tunnel with Access; a server of your own running Pangolin; frp with Caddy and Authelia.
Hansa is not adapted to, tested with or tied to any of them; these docs do not explain their setup.
Whoever reaches the page with its key can approve releases and, with the switch below on, change provider keys and every setting the page can save. The proxy must:

- Sign in every request before passing it on. A forwarding tunnel alone (frp alone or a bare port forward) leaves the page's key as the only lock: do not use one by itself.
- Use HTTPS between the browser and the proxy.
- Pass requests to `http://127.0.0.1:PORT` on the machine, leaving `hansa serve` on loopback.
- Serve the page at the root of a host name of its own, not under a path.
- Pass `X-Hansa` unchanged, and either pass `Authorization` unchanged (the first way below) or replace it (the second).
- Return hansa serve's answers with their headers: the page recognises them by `X-Hansa-Serve: 1`. Stripping it makes every answer read as not from hansa serve.
- Let through only the principal, with a second factor.

**The browser holds it.** Open `https://HOST/#t=KEY` once in each browser tab, with the key from the address `hansa web` prints.
The browser sends no fragment after `#`, so the proxy cannot record the key from the address; the page later sends it in `Authorization`.
Keeping that address in a password manager is the easy way on a phone. Two locks: the proxy's sign-in and the key.

**The proxy supplies it.** Choose a proxy that can set a request header; set `Authorization: Bearer KEY`, replacing the page's header. Adding a second `Authorization` beside it does not work: hansa serve reads the first.
The address is just `https://HOST/`; no device needs to hold the key. The page still sends API requests with no key of its own, so signing in at the proxy is enough, including after its sign-in has ended and you sign in again.
When the key the proxy sets is the account key, the page also gets the header's desk menu and can reach the account's other desks; with one desk's own key, it shows only that desk.
One lock: whoever passes the proxy's sign-in is in. The key also sits in its configuration; prefer this only with that configuration on a machine of your own, and turn on the proxy's own second factor.

When the proxy's sign-in ends and it answers instead, the page says “This answer did not come from hansa serve.” and offers **Reload** to sign in again.
Afterwards the same tab keeps its key in session storage (the first way) or needs none (the second); without session storage, reopen the address with `#t=KEY`.

From outside, while **Allow changing settings from outside this machine** (`settings_from_outside`, off by default) is off, the page may only read, answer or stop releases, and pause or resume dispatch. Saving settings and keys, testing alerts or pushes, recognizing push addresses, checking providers (Ping) and confirming top-ups require the switch; turn it on in **Settings → Lanes → General** from the machine's own address through the SSH tunnel.
Settings shows this restriction at the top of every section and locks its fields, while text remains readable and copyable.
A request counts as from outside if its `Host` is not a loopback name (`127.0.0.1`, `localhost`, `[::1]`), or it carries `Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `Via`, a non-loopback `Origin` or `Sec-Fetch-Site: cross-site`.
If a proxy rewrites `Host` to loopback, add a forwarding header so requests without those browser headers still count as outside.

When you open another desk through `/d/<id>/`, whether a request counts as coming from outside is decided by the server the browser reached and carried along (`Via: 1.1 hansa`) to the target desk's server. What may then be changed is decided by the target desk's own **Allow changing settings from outside this machine** switch, not the first server's. A server started with `hansa serve --host outside:ADDRESS` only shows: it refuses every change for every desk reached through it, as well as for its own.

## Status, work and cost on the web page

### Opening the page and its token

For opening the page and setting providers, models and prices, follow
[Getting started](getting-started.md#open-the-principals-page); for a remote
desk, use its [SSH tunnel instructions](getting-started.md#work-over-ssh).
A desk's server accepts two page keys: the **account key** (one per account,
kept in `account-web-token` beside the account's desk list in
`$XDG_STATE_HOME/hansa/` or `~/.local/state/hansa/`, mode `0600`, private to
the account's user) and the **desk's own key** in `.hansa/web-token`. The first
`hansa serve` or `hansa web` that needs the account key creates it. Every
desk's server reads it once when it starts and accepts it beside the desk's own
key. A key file that is a symbolic link, is not a regular file, or belongs to
another user is never used: the command prints one line saying why and goes on
with the desk's own key only.

`hansa web` prints `Open http://127.0.0.1:PORT/#t=<key>` with the account key.
It prints the desk's own key instead, with a line saying why, when the account
key cannot be used, or when this desk's running server was started by an older
hansa (stop it and start it again with `hansa up`). When the account key is
used and the account lists two or more desks, `hansa web` adds a line saying
the page's header lists the other desks.
When hansa serve is not running, `hansa web` says so under the address, with the command that
starts it (`hansa up`): the page opens only while the server runs.
`hansa web` prints the token after `#` (`/#t=...`): a browser sends what
follows `#` to no server, so no proxy or server on the way records it. An
older address with `?t=` still works; if an address has both, the token after
`#` is used. The page keeps
its token in `sessionStorage`, scoped to the browser tab, origin (scheme,
host and port) and page path, and removes it from the address before requesting desk data.
Reloading in that tab keeps access; another page path or forwarded port has its own
storage. If session storage is unavailable, access lasts for the current page
load; reopen the printed address after a refresh. The token is never stored in
`localStorage` or issued as a cookie, and responses use `Referrer-Policy: no-referrer`.
The HTML shell can load without a token; every API request must send
`Authorization: Bearer <token>`, and POST also requires `X-Hansa: 1`.
Query parameters and cookies do not authenticate API requests. The page's
requests carry its own origin's cookies (`credentials: "same-origin"`), which
hansa serve ignores. Every answer of hansa serve carries `X-Hansa-Serve: 1`;
an answer without it (a redirect, a 200 that is not hansa serve's, a 401 or
403 from something else) makes the page say the answer did not come from
hansa serve, with a Reload button. The page never reloads by itself, keeps
polling with the same backoff as for an unreached server, and clears the
message when hansa serve answers again.
Every tab does so: Status and Goals in their connection notice, Notes, Gaps,
To-dos, Tasks and Cost where a failed load shows, Settings in its error box
(without "save again", since another save would meet the same answer). An
ordinary failure, hansa serve down or answering with an error, still offers
Retry.

### On a phone

On a phone, the main tabs stay in one row; swipe the row sideways to reach
the other tabs. The header keeps the desk's name beside the H, cut with an
ellipsis when it is long (the word Hansa is left out there); the name gets
little room, so the tab row keeps most of the width (at 390 px, about 70 px
for the H and the name, and about 190 px for the tabs). Status tables
scroll sideways inside their own boxes, keeping buttons, task IDs and status
words readable. Long paths, commands and addresses still wrap within their
cells or cards; in a status pill only a word longer than the pill breaks.
The Failed panel counts every failed task not closed, and when it lists fewer
(the latest five) it says how many it shows.

### Renewing or revoking the page's token

After upgrading, restart the desk's server and reopen the printed address:
the token is renewed automatically when its format changes. A current token
persists across server restarts. Closing a tab discards its session storage
unless the browser restores that session. To revoke a desk's own key, stop
its server, delete `.hansa/web-token` and restart it. To revoke the account
key, stop every running desk's server, delete `account-web-token` beside
`desks.json` (in `$XDG_STATE_HOME/hansa/` or `~/.local/state/hansa/`), and
restart the servers: the first `hansa serve` or `hansa web` creates a new
account key, and each desk's server reads it once on startup (a server left
running still accepts the old key until restarted).
No browser, proxy or server setting is needed for this authentication.

### API errors

The API returns HTTP 400 with JSON fields `ok: false`, `code`, `field` and `problems` for an
invalid `days` query value (`invalid_query`, field `days`), malformed JSON
(`invalid_json`, field `body`), or a JSON body whose top level is not an object
(`invalid_type`, field `body`). `problems` is a list of explanations. Work and cost
defaults to 7 days, clamps integer values to 1–90 and accepts `all`; invalid event counts
continue to use the default of 60. An empty POST body still means `{}`.
A settings save with missing or mistyped fields can return HTTP 200 with
`ok: false` and `problems`. Other routes can return HTTP 400 with `problems`
for mistyped fields. The outside-access check reads the saved switch without
applying legacy settings migrations. A server failure such as an unreadable
record can return HTTP 500 with `ok: false`, `error` and `problems` naming the
path and failure. The server then closes the connection and the page shows the
error.

Requests passed on to another desk under `/d/<id>/` allow a body of at most
1 MiB and have one deadline of 30 seconds from connecting to the last byte
(95 seconds for Ping, 40 seconds for the alert test, and 35 seconds for a push
test). Opening `/d/<id>/` itself returns HTTP 404 (`Desk page not found.`) if
the desk cannot be shown; API and POST requests under `/d/<id>/` return JSON
with `ok: false`, `code` and `problems` (and `field` on 400):

| Status | Code | Message |
|---|---|---|
| 404 | `no_such_desk` | `This desk is not on the account's list.` |
| 409 | `self` | `This is the front desk. Open its page at /.` |
| 409 | `not_running` | `The target desk's server is not running.` |
| 409 | `port_held` | `The target desk's page port is held.` |
| 409 | `no_page` | `The target desk has no recorded page address.` |
| 409 | `not_local` | `The target desk's page is not served on loopback.` |
| 409 | `old` | `The target desk's server does not support page prefixes.` |
| 409 | `not_ours` | `The target desk's records or private page key could not be verified.` |
| 409 | `same_id` | `More than one listed path has this desk ID.` |
| 413 | `too_large` | `The request to the target desk exceeds 1 MiB.` |
| 400 | `invalid_length` | `body needs a nonnegative Content-Length` (field `Content-Length`) |
| 400 | `invalid_forward_header` | `forwarded header values cannot contain CR, LF or NUL` (field is the header name) |
| 502 | `not_reached` | `The target desk's page did not give a complete hansa response.` |
| 502 | `key_refused` | `The target desk's server refused its own page key.` |
| 502 | `no_reply` | `The target desk may have made the change, but its page did not give a complete hansa response.` |

When `no_reply` comes back after a change, the target desk may have made the
change although no complete answer came back: look at the desk before doing it
again.

### The tab title and narrow windows

The browser tab and the caption beside Hansa use the
[desk name saved by the principal](#settings-on-the-web-page). With no name set,
they use its parent folder and its own folder, such as `work/desk`.
The tab title is `Hansa · NAME`,
prefixed with the number of releases waiting for approval, open to-dos and
providers resting until a top-up is confirmed when that count is nonzero.
It updates with each status refresh.

Up to 860 px wide the tabs wrap onto a second row, so every tab stays in view
without a sideways scroll; wider windows keep them in one row. Under 640 px a
page's heading takes one column: on Status, the “Auto updates” note comes below
the tagline.

### The Goals tab

Goals lists the open goals recorded with `hansa goal add`. Each row uses the counts
from `hansa goal list`: queued/running, waiting for review, merged, failed, blocked
(waiting for the principal), open to-dos, merged chains missing evidence and
released chains, plus its lifetime cost. “Show done and dropped goals” includes ended goals with their outcome.
With no goals, the empty state explains how to record one.
Goal rows and totals use the same “Token usage”, “Estimated value” and “Unpriced
tokens” labels as Work and cost, in either language, and the same two-decimal
`US$` format (for example, `US$0.012000` is shown as `US$0.01`).

Open a goal to read the principal's reason, current decisions with their reasons,
author, time and task, and replaced decisions in a closed fold. The work section
uses `hansa goal show`: the latest task in each retry chain, state, rounds, check,
verification, merge and releases, plus open to-dos, total cost and rounds.
The English release label is “Release” for one release and “Releases” for more.
Nonempty `missing:` lines are highlighted and keep the command's exact wording;
an empty missing list says “nothing”. The labels are available in English and
Chinese; recorded text stays as recorded and displays as plain text. Task numbers
open the [task panel](#the-task-panel). Tables scroll within the page at phone widths.
The Chinese labels use the same review, to-do and token price terms as the other tabs.
See [Goals and product decisions](tasks.md#goals-and-product-decisions) for what
the counts and evidence mean.

### The task panel

A task's id, wherever the page shows one (Status's tables, lane tracks and events, All tasks, Goals, Known
gaps, the timeline, the to-dos, a release's or a goal's picture count), opens one panel for the whole page.
It sits at the right under the page's header, 680 px wide, over the page, so the table or block the id stands
in keeps its size, and the page beside it stays usable; at 640 px and narrower it takes the screen's width.
Its head stays in view while the rest scrolls: the id, the title and the state, a way back, and Close. Below
come the task's steps, what it replaces or verifies, its text and its pictures. The steps row, a table or a
fenced code block in the report scroll sideways in their own block; the rest of the report wraps.

A related task's id inside the panel (the task it replaces, its verification, the task a verification
verifies) shows that task in the panel's place; the head then offers a way back to each task before it.
An id already on that path goes back to it. An id elsewhere on the page shows that task and starts the path
again. Close or Escape closes the panel and gives the focus back to the id that opened it, or to the same
id when a refresh drew it again; choosing another tab closes it. The id says that it opens a dialog, and
the focus moves into the panel when it opens. Status's five-second refresh reads the open task again: the
same answer changes nothing, and a new one keeps the panel's scroll, the steps row's sideways scroll, the
focus and an open large picture. A task that is not there, or that could not be read, says so in the
panel.

### Pictures in task details and release cards

The task panel shows the [pictures a run kept](tasks.md#pictures-a-run-keeps) under the report
("Pictures"), and a verified task's verification's at its verification step ("What the verifier saw");
a goal's chain gives their count, which opens the task in the panel with its pictures in view. The "left out" lines stay in
`hansa show`. `GET /api/picture?task=ID&n=N` answers picture N (from 0) of the task's recorded
`pictures`, with the usual bearer token, from outside too: the kept bytes with the recorded kind as
`Content-Type`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`,
`Content-Disposition: inline` with the kept name and `Cache-Control: private, no-store`. Other parameters
are ignored. An unknown task or number, or a file that is gone, is no longer a regular file of one link
in the task's `pictures/` (opened without following a link), or no longer has the recorded size or
kind in its first bytes answers 404 `no such picture`. The page fetches each picture when its task
opens, with the token in the `Authorization` header as for its other calls, and shows it from memory
(an object URL); the token is never put in an address. The page has no content security policy of
its own, so none was widened.

A waiting release's card adds one line, "Pictures:", when the release sends tasks that kept pictures, their
own or their standing verification's: each task's id, its title cut to 60 characters and the count (the
verification's counted with it), the count opening the task in the panel as a goal's count does; past ten
tasks, "and N more". A task is sent when its record's `merge_commit` is among the commits the release
recorded; a commit from no task matches none (the card lists those as direct commits already), and of a
release over 200 commits only the recorded 200 are matched. The line is built from records alone (no
picture file, no git), so a picture gone since keeps its recorded count and opening it shows what the
task panel shows. `/api/status` gives each release row `picture_tasks` (`{id, title, pictures}`, at
most ten) and `picture_tasks_count`, from outside too; `hansa release --show` is unchanged.

### How the Goals tab updates

The read-only `/api/goals` route requires the usual bearer token. It returns an
array combining each `goal list --all --json` record (including `counts`) with
its `goal show G --json` record, including cost. It shares one full events-file
read across the goals, supports gzip and returns 304 for an unchanged ETag.
The tab fetches when opened and once a minute while it and the document are
visible. Failed requests retain the last report with a reconnection notice and
retry button; consecutive failures increase the interval up to ten minutes.
Returning to the tab or document requests fresh data immediately. Requests do
not overlap; the next interval starts after the request finishes. Expanded
decisions stay open across updates, and a 304 leaves the displayed details in
place. This tab only reads records; changes are recorded through the commands.

### Finding a task in All tasks

All tasks lists every work task, newest queued first, 50 per page through to the
oldest. Each line shows its number, title, lane, current state, queued time,
ended time and standing verification verdict. These come from
`tasks/<id>/meta.json`: `id`, `title`, `lane`, `state`, `created`,
`finished`, and the last definite verification verdict (`holds`, `holds, with
notes`, or `does not hold`). Later `unsure` or missing verdicts do not replace it;
with no definite verdict, the latest verdict given is shown. Ended is the saved
worker finish time, not the merge time. Missing fields stay blank. Original tasks
and their follow-ups both appear; an original's state remains Replaced.
Verification tasks have no rows of their own. Click a line or its number to open
the task in the [task panel](#the-task-panel), as on Status: text, report, changes, check,
verification links and steps. The table's columns keep their widths. Titles and reports
are displayed as plain text.

State, lane, title words and queued-time filters combine. Title words are matched
without case, and every word must occur in the title. Queue periods are the same
rolling 1, 7, 30 and 90 days or all history as Work and cost; all history is the
default. A bounded period leaves out tasks without a recorded queue time. Lane
choices include lanes in old task records. Changing filters starts at page one;
Previous page and Next page move toward newer and older tasks. Returning to the
tab refreshes its records while keeping its filters for this page load.
`/api/tasks` accepts `page` (starting at 1), `state`, `lane`, `words` and `days`
(`1`, `7`, `30`, `90` or `all`), with the usual page key. It returns `rows`,
`page`, `pages`, `total`, `states` and `lanes`; out-of-range pages use the nearest
available page. Invalid page numbers or periods return HTTP 400. It reads task
metadata once per request, without git history, reports or logs.

### Known gaps

Known gaps lists verification notes and notes added directly, oldest first,
including notes from closed tasks. The coordinator can record a small defect
with `hansa gaps add "what" "why it can wait"`, which marks it `later` with
that reason. Each row shows the note ID, its source, the whole note, the latest mark (none yet,
later, wontfix, fixed or queued), its reason, who marked it and when. A queued mark
links to the task that is fixing the note. Source shows the verified task's
title (click to open that task in the task panel) or who added the note.
The mark filter
defaults to unmarked notes and those marked later; All includes every note,
and each mark can also be selected alone. An empty selection says “No known gaps”.
Use `hansa gaps mark ID fixed|later|wontfix "why"`
or `hansa gaps mark ID queued T ["why"]` to mark a note. Returning to the tab
refreshes its records and keeps the filter for this page load.
Text and reasons display as plain text, with the keys hansa
knows removed. `/api/gaps` reads the same saved notes as the command and requires
the usual page key.

### How Status refreshes

Status refreshes every five seconds while Status is visible. While an input,
textarea or select has focus, background refreshes update the header but leave
the tab's fields in place. With focus on a button or link, the lists keep
updating and focus returns to the same action on the same record, if it is
still available. An open task panel stays open. Submitting an action refreshes
the tab immediately. Unsent release approval or stop reasons survive these
redraws in this page's memory. Each draft stays with its release and action,
and is dropped when that action is no longer available. Reloading or closing
the page discards the drafts.

### Provider readiness on Status

In the provider table, a provider without a recorded Ping says “not checked yet”
in a neutral colour. Green “ready” requires a successful recorded check and no
current blocking problem. A failed last check has a warning; a current problem
(such as low credit or a rest) takes precedence. The last check's result, detail
and time remain visible. These labels do not change which providers can be
scheduled; an unchecked provider can still be tried.

### The header and its summary line

The header shows the saved desk name under Hansa at every width, or its last
two path folders, such as `shop/desk`, when no name is set.
Long names are cut with an ellipsis; hovering shows the whole name.
The summary stays one line high, on its own row in narrow windows.
While a warning holds (paused, server not running or unreachable, coordinator
unreached, low disk or memory, a failing alert command, alerts held by the hourly
limit, and the other status notes), the summary shows every warning together, in
order and separated by `·`, and stays on them until they clear; the routine items
stay in the list below. With no warning, it cycles through desk, dispatch, server,
version, install time and current time.
Short items change about every four seconds. A long item rests briefly, moves
from its start to its end at reading pace, and rests again before the next item;
a lone item, or the warnings, repeat that movement. With reduced motion, long items are cut with
an ellipsis instead, while routine items still change. Refreshes keep the current item
and its progress, updating its text; a removed item gives way to the next, and once
the last warning clears the routine items start again from the desk.
The dot keeps the summary's overall status colour. The list button at the end
opens all items in full, with warnings marked, over the page below the header.
It stays open and updates on refresh. The button again, a click elsewhere, or
Escape closes it. Both header buttons are reachable with Tab; Escape returns
focus to the button that opened the list or menu. On the Chinese page, the desk
and version items are labelled
`工作台` and `hansa 版本`; the English current-time item uses `now`, as `hansa status` does.

### Switching desks from one page

On a page opened with the account key, when the account lists two or more
desks, the desk's name in the header opens a menu of the account's desks.
A number beside the name counts the releases, to-dos and blocked tasks waiting
for the principal on the other desks (hidden when zero). Each row in the menu
shows one desk: the current desk is marked (`this desk`), along with what waits
for the principal (releases, to-dos, blocked tasks) and how many tasks are
running and waiting for review. When two desks share a name, the menu shows
their folder paths instead.

Choosing another desk opens its page at `/d/<id>/` on the same server (or back
at `/` for the server's own desk) without asking for the key again: the page
keeps the key for that page path in the browser tab's storage and never puts it
in an address. A desk that cannot be shown this way cannot be chosen, and its
row says why and what to run:

| Reason (`pass.why` / problem) | Shown in the menu | Command shown |
|---|---|---|
| `not_running` | Its server is not running. | `hansa --desk DIR up` |
| `port_held` | Its page's port is held by another program. | — |
| `no_page` | It has no page address yet (its server has not served a page). | — |
| `not_local` | Its page is served beyond this machine's own address, so it is not passed on here. | — |
| `old` | Its server is an older hansa that cannot show its page here. | `hansa --desk DIR web` |
| `not_ours` | Its records or private page key could not be verified. | — |
| `same_id` | More than one listed path leads to it. | — |
| `folder is gone` | Its folder is gone. | `hansa desks --forget DIR` |
| `folder cannot be read as a desk` | Its folder cannot be read as a desk. | — |
| Unreadable records | This hansa cannot read its records (another hansa version may keep it or a file may be damaged). | `hansa --desk DIR status` (from its own installation) |

The page asks the server it was loaded from for the desk list (`GET /api/desks`)
on load, when the menu opens, when the tab becomes visible again, and once a
minute while the page is visible. A page opened with one desk's own key shows
no desk menu and learns nothing of the other desks.

`<id>` in `/d/<id>/` is 12 hex characters made from the desk folder's real path
(`hansa desks --json` gives each row's `id` and `pass`). The server the page
was loaded from passes reads and changes under `/d/<id>/` on to that desk's own
server on this machine, authenticating with that desk's own key. It takes only
the account key for `/d/<id>/` (its own desk key is refused), and only for a
desk on the account's list.

### Releases, to-dos and top-ups waiting for the principal

When releases await approval, to-dos are open or providers need a credit top-up,
Status puts them just below its heading, before the pipeline and summary cards.
Each to-do shows its number, what the principal must do, why only they can do it (if given),
whether work waits, and when it was recorded. To-dos are
read-only: the principal answers in the conversation and the coordinator records
the outcome and closes them.
The credit group is labelled **Top-ups to confirm**
(**等你确认充值** in Chinese). Each provider waiting for credit shows its name
and when the rest began, with the same **Topped up** button as Settings, Providers
directly underneath.
Confirming a top-up removes that waiting item and updates the count. Usage-limit
rests end by themselves and do not appear among the principal's waiting items.

Release controls remain beside their number and lane/target, with the command
below. Only lists longer than five lines, such as commits, files and a to-do's
remaining lines, fold and open on a click. Notes and warnings stay visible.
Open folds stay open across status refreshes until closed or their item stops
waiting. Folded release lists keep their styling and scrolling. Reloading or
closing the page discards the fold state. Controls wrap in narrow windows.
Recent releases stay further down. With nothing waiting, the pipeline follows the heading.

### The To-dos tab

The To-dos section lists every item, open and closed, newest first, 50 per page,
with an all/open/closed filter. It includes the outcome and closure time. Nothing
is trimmed. Requests recorded by older versions appear here too, and open ones
can be closed with the same command. Old page answers remain visible as outcomes.
The page has no endpoint for recording, answering or closing to-dos;
`GET /api/todos?page=1&state=open` reads them with the usual bearer key.
Omit `state` for all items or use `closed`; page numbers are clamped to the
available pages. Text, reasons and outcomes display as plain text. A task id in a
to-do's text or its outcome (`t` and four or more digits, as hansa makes ids) is a link
that opens the [task panel](#the-task-panel), also next to punctuation or Chinese text
(`任务t0123，`); a verification note's id (`t0123.1`) links its task's part, and the same
letters inside a longer word (`at0123`, `t0123x`) stay text. The same holds for a to-do's
text on Status. An id that names no task opens the panel, which says that there is no
such task.

### The pipeline strip and lane tracks

The pipeline strip shows queued tasks, running workers, running checks, awaiting
review, running verifications and merge checks. Queued counts the queued
list; workers and checks split the running tasks by their current step, excluding
verifications. Awaiting review counts review tasks with no verification running
(including those whose verification is queued); running verifications counts their
running verifier tasks, including a verifier's check. Each task appears in one box.
Merge checks include those queued. A separate box counts waiting releases
plus open to-dos. Clicking a box with a list scrolls to it. The running stages
scroll to the lane tracks. Zero counts are dimmed. The queued, merging and waiting-for-review
tables appear only when they have rows. When there is no active work, Status
shows the task progress empty state.

Below the strip, lane tracks replace the Lanes and Running tables, with running
workers, checks, verifications, merge checks and lane tries first, then dimmed lanes,
preserving status order within each group. Each retains the providers in order,
their models, the active provider and model, task link and title, browser marker and check timing. The
merge and verify lanes also name the lanes they serve and the work they accept.
The marked step distinguishes workers, checks, verifications (with their parent task)
and merge checks. A running merge check still appears on its occupied lane if that
lane is unmarked as a merge lane. The elapsed bar counts from the same start as
the server's timeout: the task's start through its first check, and the check's
start for a retried check (`check_retry` in `/api/status`). The row's check text
still shows the check's own minutes and the task's total minutes. The bar uses
the running item's `limit_min` from `/api/status`: tasks and verifications
use their lane's `timeout_min` (240 by default); merge checks use the occupied
lane's `merge_timeout_min`, falling back to its `timeout_min` and then 240.
The bar warns past three quarters. The line below
shows the estimated start time, replies, idle minutes, last note and lane queue
count; unavailable progress reads `—`. Free lanes with no queue show their
name, providers and models, and free pill, without a step track; a free merge or
verify lane also shows its role sentence in the same line. Free and queued lanes
are dimmed, tries are named, and sandbox holds have a held pill and show their reasons.
Warning pills, including sandbox holds and queued counts, use a warning triangle.
The Providers table shows the model and its effort in the Model column, and
any current rest in the Now column. Set the default rest in Settings, Providers.

### When the page cannot reach hansa serve

When `hansa serve` is stopped,
the picture still shows the desk's records; the page's status line warns once
that new tasks will not start.
When the page gets no answer at all (the server stopped, the tunnel closed, the
laptop woke up), the header no longer says the server runs: it says the page
cannot reach `hansa serve` and that `hansa up` starts it. Status keeps the last
data with a notice saying the same, the time of the data, and a Retry button;
polls back off up to a minute, and the next poll or Retry that gets an answer
clears the notice. A write in that state (Release, Save settings) says, in the
page's language, that the page cannot reach `hansa serve`, that nothing was sent,
and that `hansa up` starts it again, rather than the browser's "Failed to fetch".
The To-dos tab only reads: it shows the shorter message that the page cannot
reach `hansa serve` and that `hansa up` starts it again, with Retry.
A page opened without its token, or with a wrong one, shows only "Forbidden: open
the address printed by hansa web" in its language and stops polling.
When fetching `/api/status` fails, both parts show
an error in place of their previous figures. An events fetch failure appears in
Recent events and leaves the status picture visible.
An internal server failure returns HTTP 500; its error details are included only
when the request carries the bearer token, including a failure to read the public
page's file at `/`.
At widths up to 640 px the strip's stages and lane steps take two rows; labels
wrap between words, the principal box follows below the stages, and tracks fit
the page without horizontal scrolling.
The picture has no animation and uses the page's English and Chinese dictionaries.

### The 24-hour timeline in Work and cost

Work and cost shows a rolling 24-hour timeline below the totals and their
explanation, above the breakdown tables. Its window stays at 24 hours for every
selected cost period. It has one row per current lane
(including empty lanes), with hourly marks from 24 hours ago to now. Removed
lanes are omitted. Workers, lane checks, verifications, merge checks, lane tries
and releases each have a palette colour; failures are red. Running work extends
to now with a fading, dashed end. Work crossing the left edge is clipped there.
A task's segment shows its task ID inside it when the whole ID fits the segment's
width (the first ID, for a merge batch); a narrower one stays plain.
Hover, focus or tap a segment for its kind, task IDs and titles (or release number
and target), original start, minutes and result. Clicking a task segment opens
its task in the task panel, as its ID elsewhere does; a merge batch names all its tasks.
Concurrent pieces stack within their lane's row so each remains selectable.
Checks that could not run say so. The legend and details use the page language.
The axis fits the page on phones, with fewer hour labels but all hourly marks;
labels have an opaque background so adjacent grid lines do not cross their text.
History loads when Work and cost opens, at most once a minute, independently of
the cost report. Read failures appear in the timeline section, keeping the last
successful timeline when available.

### The timeline's API and records

`GET /api/timeline` uses the same bearer authorization as the other page endpoints
and only reads records. Its top-level `start` and `end` are Unix seconds bounding
the window. `lanes` is an ordered list of `{lane, segments}`. Each segment has:

- `kind`: `worker`, `check`, `verification`, `merge`, `try` or `release`;
- `lane`: the lane that executed it, including a dedicated merge lane;
- `started`, `ended`: original Unix times (`ended: null` for running work);
  an unknown older start uses the window's left edge;
- `start`, `end`: drawing times clipped to the window;
- `minutes`: elapsed minutes from the original start, to two decimal places;
- `running`, `failed`, `could_not_run`: flags for presentation;
- `result`: the recorded state/verdict, or `running`, `done`, `passed`, `failed`,
  `stopped`, `queued`, `cancelled` or `could_not_run`;
- `tasks`: `{id, title}` entries, including every member of a merge batch;
- `release`: `{id, target}` for a release, otherwise `null`.

The view is `hansa.views.timeline(desk)`; `timeline_data(lanes, tasks, events,
releases, tries, at)` builds the same data from records without a web server.
Worker and verification boundaries come from `task_started` / `task_finished`;
`started` / `finished` and earlier attempts' `ran_from` / `ended` supply record
boundaries. A verification uses its task's verdict. Lane checks pair
`check_started` with `task_checked` (or `check_killed` before a retry); records
retain `check_started` and the check's `seconds`. A refused check without a
start is a labelled point at `task_checked`. Merge checks pair
`merge_check_started` with `merge_checked`, `merge_check_ended` or
`merge_check_killed`; `members` makes a batch one segment. Their records retain
`merge_check.started` or a result's `at` and `seconds`, and the execution `lane`.
Lane tries pair `lane_try_started` / `lane_tried`, supplemented by the lane's
try record's `started` / `ended`. Releases pair `release_started` with
`release_ended` or `release_stopped`, supplemented by their `started` / `ended`.
Records supply running and crossing work and ends saved before a finish event
could be appended. Event pairs preserve earlier runs and retries; an end
following another end does not duplicate a merge check.

The endpoint reads the event log backwards in 64 KiB blocks to the start of the
window, skipping damaged lines. An end explicitly saying that work never
started (a task cancelled before launch, a refused check or an unstarted release)
does not trigger an older-history search. A refused check remains a labelled
point at its end. For a crossing pair, the endpoint first takes the start from
the task, earlier run, release or lane try record. Only when no matching record
supplies it does it search older events, stopping seven days before the window.
If no start is found within that limit, the segment begins at the window's left
edge; its minutes then count from that edge. It keeps recovered boundaries in
memory until their ends leave the window, including earlier tries whose lane
record has since been replaced. A replaced or truncated log invalidates the
remembered boundaries. Thus neither a server restart nor a new unmatched end
causes a search through the desk's entire history. Existing status responses
and command output do not include timeline data.

### Status summary cards

Status also shows the last 24 hours in summary cards and puts pending release
decisions and to-dos first. Its Auto updates mark carries the note about
five-second updates and keeping controls in place while editing. Empty
states explain where new activity will appear. The task panel remains open across
refreshes. Release approvals, refusals and stops keep their existing controls.

### Dates, times and durations

Dates and times follow the page's selected Chinese or English language, including
the lane's estimated start time. In the task panel's steps row, times show hours and
minutes, with the month and day added for a different local calendar day; seconds
are omitted. Durations below 90 seconds use seconds; longer durations use minutes,
with one decimal below 10 minutes and whole minutes from 10 minutes onward.

### Why a queued task waits

Queued tasks show their waiting reason in the page's language, both in the queue
and under a lane's queued count. `/api/status` keeps the English `waiting` field
and adds `waiting_code` and `waiting_values`. The command views still use the
same English sentence. Codes and values are:

| Code | Values |
|---|---|
| `after` | `task`, `base`, `dependencies`: each has `task`, `latest`, `state`, `why`, `held` |
| `paused` | none |
| `desks_list` | none; `waiting` says why the account's list of desks cannot be read |
| `disk` | `volumes`: each has `mount`, `free`, `floor`, `again` (the free space needed to resume) |
| `memory` | `available`, `floor`, `again` |
| `no_work_lanes` | none |
| `no_lanes` | none |
| `slot` | `running`, `concurrency`, or none |
| `task_record` | none; `waiting` names the broken task record that may hold the lane |
| `ready` | `lane`, `provider`, `server` (up, busy, gone or stuck), `seconds` since the last round |
| `lanes` | `reasons`: ordered `{code, values, text}` objects, with each English clause in `text` |

Lane reasons in `reasons` are:

| Lane reason | Values |
|---|---|
| `missing_lane` | `lane` |
| `after_lane` | `lane`, and the dependencies' `repo` and `base` |
| `merge_lane` | `lane` |
| `verify_lane` | `lane` |
| `start` | `lane`, `cause` and the hold's `why` |
| `sandbox` | `lane`, `kind` and the sandbox's `why` |
| `busy` | `lane` |
| `providers` | `lane` and ordered `providers` reason objects |

Provider reasons in `providers` are:

| Provider reason |
|---|
| `missing_provider` |
| `no_endpoint` |
| `no_key` |
| `credit` |
| `model` |
| `rest` |
| `unreachable` |
| `unknown` |

Their values have `provider`, `since`, `until`, `minutes`, `how`
(`reset`, `fixed`, `shared`, `credit`, `model` or blank) and `why`; `credit` can add `plan`,
`model` adds `model` and the provider's `kind` (which says where its model is changed, and whether a key may be
the cause: only for a compatible endpoint), and a `rest` for a lost login or a rejected key adds `problem_message`,
whose sentence gives the reason and its remedy once. The page gives login advice only for that rest, and for an
old record that does not say why it rests; a `shared` rest says that another desk found the usage limit. Unused values can be null or blank.
Sizes include their units, and times are Unix seconds. Unknown codes, including
nested ones, keep the server's English sentence. Error details and names remain
as the server sent them.
Login and rejected-key rests also keep the server's recovery sentence in both
page languages, including the login command or how saving a new key restores it.

### Messages in the page's language

Status warnings (coordinator reachability and mod startup, server code, srt,
alert commands, low memory and low disk), task failure and hold reasons, and
provider problems and check details use the page's language. Settings also
translates credit rests and uses Chinese minutes. Release answer refusals say
when to reload and answer again; failed releases explain recovery in Chinese.
Names, paths and quoted program output retain their original spelling.

The API keeps its English fields and adds companion `{code, values, text}`
messages (`FIELD_message`, `unreached_messages`, resource `low_message`,
`provider_credit_messages`, `provider_model_messages`, and release `problem_messages`). The page chooses
the wording; unknown codes retain `text`. Historical reasons are decoded only
when they match a known complete form, so unfamiliar messages remain readable.
Provider checks save the same detail message returned by `/api/check`, so their
wording survives a page reload.
Task details carry `text_parts` for generated reason lines; user text and reports
stay untouched. Terminal `hansa status` and `hansa show` remain English.
Settings save errors and push-address refusals keep their existing handling.

### Recent events

Recent events keeps the newest 20, with their times. The page reads the log from
the end in 64 KiB blocks, reading each byte at most once per request even when an
event spans many blocks. Unicode line boundaries are preserved; a damaged final
line is skipped. Requests filtered by event kind still search the whole log.
These kinds use a short sentence in the page's language and a task link when they
carry `task`:

- Tasks: `task_started`, `task_finished`, `task_merged`.
- Checks and verifications: `check_started`, `task_checked`, `check_killed`,
  `check_rerun_queued`, `verification_closed`.
- Merge checks: `merge_queued`, `merge_check_queued`, `merge_check_started`,
  `merge_checked`, `merge_check_ended`, `merge_check_killed`,
  `merge_check_cancel`, `merge_check_base_moved`, `merge_batch_split`.
- Releases: `release_asked`, `release_answered`, `release_started`,
  `release_ended`, `release_void`, `release_forbidden`, `release_waits`,
  `release_stopping`, `release_stopped`.
- Lane tries: `lane_try_queued`, `lane_try_started`, `lane_tried`,
  `lane_try_withdrawn`.
- Sandbox holds: `sandbox_held`, `sandbox_ready`.
- Provider rests and the server: `provider_credit`, `provider_model`, `server_stopped`.
- A day's other work: `task_added`, `task_cancel` (closed, when `hansa close`
  wrote it), `task_not_started`, `task_after_held`, `start_held`, `paused`,
  `resumed`, `ask`, `ask_closed`, `key_set`, `key_removed`, `settings_saved`
  (by whom, and which settings), `provider_checked`, `srt_tried` (the sandbox
  tried as the server starts), `disk_low`, `disk_ok`, `task_record_broken`.

Other kinds are folded into one line, “N other records”, after the sentences;
opened, it shows them with their raw event name and `key=value` text, and stays
open across refreshes. A missing check
result reads as unknown; a check that could not run says so. `task_added` says
“Task added” (or “任务已添加”) when no lane is recorded; with a lane it names it.
`release_waits` names the lane and target and says the release needs the principal's
answer again because its target left the releases-without-asking list or no longer
matches what that list recorded.

### Work and cost periods and the work calendar

Work and cost offers the last 1, 7, 30 or 90 days and **Since the desk began**,
with token usage, estimated value and unpriced tokens above the six category tables.

Above the period choice, the work calendar shows one square per local day from
the desk's start through today (including today's usage so far), capped at the
last 53 weeks. Weeks run left to right with Monday at the top; dates before the
desk began and after today stay blank. On phones the panel scrolls sideways,
opening at the newest week. Hovering a day shows its date, tokens and `US$`
value, using the same totals as **By day**; screen readers read these values
when a day has focus.

The scale top T is the greater of 10,000,000 tokens and the nearest-rank 90th
percentile of visible days with tokens (sorted position `ceil(0.9 × N)`). Empty
days use the empty shade; positive days use four shades, up to T/4, T/2, 3T/4,
and above 3T/4, including days above T. The legend names T and whether the
percentile or floor set it. The page requests `/api/cost/calendar` when the tab
opens, at most once a minute, independently of the selected period. This keyed
endpoint returns `start` and `today` as local date keys and `days` as the report's
`by.day` totals within those bounds; zero-usage dates may have no row. A calendar
error stays in its panel while the period report loads as usual. After a failed
request, reopening the tab or retrying the period report retries the calendar
immediately.

### What Work and cost counts

Money on the Status and Work and cost pages uses `US$` before every amount,
including table cells, chart labels and tooltips (for example, `US$305.31`).
Currency headings and notes say **USD** in English and **美元** in Chinese.
The price form keeps its USD-per-million-token units; downloaded CSV data and
values sent to the server are unchanged.
Alongside these totals it counts:

- Tasks finished and failed, once per task, from `tasks/<id>/meta.json`'s
  outcome and `finished` time; automatic retries are not extra tasks. Successful
  tasks count as finished even after merging, including while a merge is pending.
  A replaced task keeps its original `ended_as` outcome, so both it and its
  follow-up count independently. Verifications count separately.
- Tasks merged, from each task's `merged` time. Finishing and merging in different
  periods contributes to each period's respective count.
- US$ per merged task, from the period's estimated value (the same total the page
  shows) divided by the tasks merged in it (`usd_per_merged`); with no merge it
  shows "—".
- Merged at the first try: the share of the tasks merged in the period that were
  not follow-ups made by `hansa retry` (`merged_first_try` of `merged`), shown
  with its counts. A follow-up made by `hansa retry` counts as sent back, once,
  even when it is itself a retry of a retry. With no merge it shows "—".
- Approximate lines added and removed by those merged tasks, parsed from the
  saved `stat` (`git diff --shortstat` at task completion) in their metadata;
  the page never runs git to obtain these counts. Tasks without a readable size
  record are excluded and their number is shown. An insertion-only or
  deletion-only record contributes zero on the other side. Binary and rename-only
  records can contribute zero lines. A replaced original contributes no lines
  unless it was itself merged; a merged follow-up contributes its own size once.
  These are task change sizes, not net repository growth: overlapping changes,
  later reversions and merge conflict resolutions can differ from the sum.
- Completed verifications, from tasks of kind `verify` with outcome `done`, by
  `finished` time. Their `verdict` counts as held (`holds` or `holds, with notes`),
  did not hold (`does not hold`) or unsure (`unsure`). A missing verdict contributes
  only to the verification total. Closing a verification retains its result.
- Verifications that held: the share held among the verifications with a verdict,
  held, did not hold or unsure (`held` of `verdicts`), shown with its counts. With
  none it shows "—".
- Releases asked for, from `.hansa/releases.json`'s `asked` time, including refused
  and failed requests; releases that went out, from records with state `done`, by
  `ended` time.
- Worker and verifier hours, from each task's `started` to `finished`, and every
  retry or recovered run's `ran_from` to `ended` in `attempts` and `earlier_runs`.
  Runs without token usage still contribute time; runs without both timestamps
  cannot. A run's entire duration counts in the period it ended, even if it
  started earlier. Concurrent runs add their hours; checks and release commands
  are not worker time.
- The coordinator's turns with a step in the period (`coordinator_turns`), and
  the time it worked in them (`coordinator_hours`): each turn from its first
  step in the period to its last, from the coordinator's session records, as
  `hansa cost --turns` counts them ([What work costs](tasks.md#what-work-costs)
  says which sessions count).

### Cost periods and the cost API

Periods are rolling windows of N × 24 hours, including the starting instant.
All history uses the same records without a lower time limit and reads no git
history, the coordinator's and its helpers' session records included (its
working folder's from when the desk began): hansa
reads them once for the usage and the turns, about 3 seconds for 500 MB of
records (a busy coordinator's month) on a laptop. `/api/cost?days=all` selects all history (`days: null` in
the response); `days=90` selects 90 days. Both use the usual page key, including
`&rows=1` for CSV data. `work` holds the counters, including `lines_added`,
`lines_removed`, `lines_omitted`, `merged_first_try`, `verdicts`,
`usd_per_merged` (null when nothing merged), `coordinator_turns` and
`coordinator_hours`;
`work_chart` supplies the work chart's `interval` and `buckets`. CSV retains its usage rows and columns;
all-history export is named `cost-all.csv`.

### Unpriced tokens and the cost chart

Unpriced models and a coordinator that is not counted remain explicit warnings:
`coordinator_uncounted` says why, `coordinator_uncounted_kind` names the reason
(`user`, `untied`, `login`, `missing` or `unreadable`) and
`coordinator_uncounted_where` the folder or file it names, for the page's
translation. Dollar values are an estimate, not a bill. A
bar chart above the day table shows each returned day's USD value at the
principal's prices, in date order. Each bar's accessible label and tooltip give
the full date, amount and any unpriced token count; a warning mark identifies
days whose tokens are partly or wholly unpriced. Narrow screens keep all bars,
with fewer visible date and amount labels. The last label is anchored at the
right with a fixed share of the chart width and unwrapped text so it stays
readable above the table. The day table is unchanged. The chart
uses `/api/cost`'s `by.day` date keys, `usd` and `unpriced_tokens`; it does not
price tokens in the browser. Dates missing between the first and last returned
day appear as empty bars with their date and no amount, using calendar arithmetic
on the date keys alone. The chart does not extend beyond those dates: the API's
cost day rows supply no calendar boundaries or desk timezone for the period's ends.

### The work chart

A separate work chart below the cost chart shows finished and merged task
counts, using the same outcome rules and period boundaries as the totals.
For 1, 7 and 30 days it has exactly that many rolling 24-hour bars, labeled by
the ending date. For 90 days and all history, it groups work into calendar weeks
starting Monday in the desk's local time, with partial first and last weeks.
All history starts with the earliest recorded finish or merge (or today for an
empty desk). Empty intervals retain a zero bar. The upper segment counts tasks
finished and the lower counts tasks merged; a task can contribute to both.
Hovering or focusing any bar shows its local start and end times and both
counts as text; its accessible label carries the same information. The work
chart also appears when there is no token usage. Counts are supplied by the
API, rather than derived from usage rows or git history.

### Empty periods, failures and CSV export

A period without usage rows shows the usage empty state. A failed range change
identifies the old report that remains visible and disables
export until a report loads successfully. Retry requests the selected range.
CSV export keeps the original rows and columns, uses the range selected when the
export started, and reports success or failure. Text cells starting with `=`, `+`,
`-` or `@`, including after leading whitespace or ASCII control characters, and
cells starting with a tab, carriage return or newline receive an apostrophe prefix
so spreadsheets treat them as text. Keep this prefix when opening the CSV in a
spreadsheet; actual numeric values stay numeric. Both pages share the settings
page's native CSS and JavaScript controls and reduced-motion support.

### What the page remembers in a browser tab

The page keeps its key and navigation for the current browser tab in
`sessionStorage`, scoped to the page path (`hansa.token`, `hansa.tab`,
`hansa.settingsSection` and `hansa.costPeriod` at `/`, and prefixed with the
path—such as `/d/<id>/hansa.token`—on another desk's page):
`hansa.tab` is written whenever Status, Goals, All tasks, To-dos, Gaps, Notes, Settings or Work and cost is shown (including
startup), `hansa.settingsSection` whenever a Settings section is shown, and
`hansa.costPeriod` when the Work and cost range changes. When you switch desks
from the header menu, the page writes the account key into the target desk's
page-path entry before navigating, so the key is never placed in an address.
Reloading restores those choices;
a fresh browser tab starts on Status. An address containing a token (`#t=`,
or an older `?t=`) always opens Status, where releases and to-dos wait for the principal.
Unknown saved choices fall back to Status, Providers and 7 days.
Scroll position and expanded Status details are not stored.

### The page's language and the GitHub link

The globe button near the end of the header opens a small menu offering `中文`
and `English`, with the current language marked. Clicking elsewhere or pressing
Escape closes it. Opening either header menu closes the other.
Choosing writes `hansa.language` in `localStorage`
(`zh-CN` or `en`) and reloads, keeping navigation. Unsaved Settings text triggers
the browser's usual warning before leaving; accepting the reload discards it.
If the viewer stays, the language choice applies on the next load.
The choice applies across visits and browser tabs;
without a valid choice, a browser language starting with `zh` selects Chinese,
and other languages select English. The HTML `lang` attribute matches the shown
language. If storage is unavailable or throws, the page still works with its
usual defaults for the choices it cannot read or keep.
The GitHub icon beside the globe at the right end of the header opens
[Hansa's repository](https://github.com/FrostNovaOrg/Hansa) in a new tab, with its
accessible name and tooltip in the page's language.

### Notes on the web page

Notes shows the files in the desk's `notes/` and its subfolders (`sub/deep.md`,
named with their folder), most recently modified first,
with their size, modification time and the Markdown headings that `hansa notes`
lists (headings inside fenced code are ignored). Show archived also includes the files
in `notes/archive/` and its subfolders. A missing or empty folder shows No notes. Choosing
a file shows its text as plain text, including Chinese; Markdown and HTML are
never rendered. The preview contains at most the first 1 MB (1,048,576 bytes),
with a truncation notice and any incomplete final UTF-8 character omitted.
Files that contain invalid UTF-8 or NUL bytes are listed as non-text and cannot
be displayed. hansa removes known keys from names, headings and previews, as it
does from reports. Browsing never changes the notes.

`GET /api/notes` lists these files; `archived=1` includes the archive. Each record
has `name`, an opaque `id`, `size` in bytes, `modified` in Unix seconds, `binary`,
`truncated` and `headings` (zero-based line, level, text). `GET /api/note?id=ID`
returns the metadata and preview `text` of any listed file, in a subfolder too;
`name=FILE` also accepts a filename directly in `notes/` or `archive/FILE`. Both
requests require the usual bearer page key. Invalid paths and unavailable files
return HTTP 404. With `name=`, other subfolders, absolute paths and `..` are
refused before opening anything; folders that are links are passed over unopened. Reads open directories and files without
following symbolic links and check the opened file is regular with exactly one
hard link. These checks prevent note browsing from exposing files elsewhere;
keep them while the page reads notes from the filesystem. Headings and UTF-8
validation cover the whole file even when its preview is cut.

## Settings on the web page

The read-only **Changes** section starts folded. Opening it shows the newest 50
settings changes: time, actor or command, setting path, and old → new values.
**Show 50 more** extends the list; filter by a lane or provider name, including a
removed one. Withheld values stay withheld, and long values retain their recorded
truncation markers. New key records distinguish setting from clearing a key,
without recording its value; older records still say only that it changed.
History loads only when opened and refreshes at most once a
minute while visible and open, separately from Status. `GET /api/history` uses
the page token, gzip and ETags, with `last` (default 50) and optional `kind`
(`lane` or `provider`) plus `name`; invalid filters or limits return HTTP 400.
It returns `recording_since` and `entries`, shared with `hansa explain history`.

Settings are grouped into Providers, Coordinator, Lanes, What workers
may not read, Releases, Alerts and Prices. Select a group in the directory; full
explanations and other read-only lane fields expand in place. Network, write and
allowed-command rules remain visible, as do the warnings needed before saving.
Providers includes the rest minutes that apply to every provider.
What workers may not read shows, read only above the principal's own box, the
built-in list for this system (`home_secrets()`, with `~` for the account's home
and full paths for a separate `HOME` used by `hansa serve`),
how many of its places exist on this machine, and, opened, the whole list with
those first; `/api/settings` carries it as `built_in_no_read` (`path`, `exists`:
one `lstat` each when the page asks, no file read).
The list includes shell startup names in each home, such as `~/.zshenv`,
`~/.zprofile`, `~/.zshrc` and `~/.bashrc`, including missing ones. Workers and
verifiers cannot read them; the coordinator keeps access to its shell startup
files. Missing startup paths are left out of run sandboxes so nothing is
created in the home folder. See [the sandbox](sandbox.md#what-workers-and-verifiers-may-touch)
for the full shell list and its use by Codex, setup and check commands.
Under it, the same part
names the home of each saved Codex provider (kind `codex`) and
[Antigravity](antigravity.md) provider (kind `antigravity`), as set, with `~` for
the account's home folder: every run is kept from it but that provider's own
runs. `/api/settings` carries them all as `codex_homes_no_read` (`provider`,
`path`); nothing there is edited.
A refused Codex field (`code: field_rule`, `reason: codex`) also carries `rule`
(`path`, `web_search`, `features`, `account_home`, `account_codex`, `overlaps`,
`inside_denied`) and the paths it names (`value`, `path`, `place`, `lane`, and
`alias` when one folder is spelled two ways), so the page words it in its own
language at the field; a rule it does not know keeps the server's English.
A refused Antigravity field carries `reason: antigravity` and the same rules, with
`account_gemini` (the account's `~/.gemini`) in the place of `account_codex`, and
without `web_search` and `features`. A home of one of these two kinds may not be,
be inside or be above a home of the other kind (`other_kind_home`).
Remove refuses a provider used by the coordinator or any lane. Choose another
provider for the coordinator first; for lanes, ask the coordinator to move the
named lanes to another provider before removing it. Selects show the draft's
value even if it no longer matches a known choice.

A provider entry may use another entry's connection: an entry with `connection`
names that entry and holds only `connection`, `model`, `effort` and `note`. Runs,
checks (`hansa ping`), the coordinator and the rests' login use the named entry's
`kind`, endpoint (`base_url`), login folder (`config_dir`), Codex program and home
and its other Codex fields, Antigravity program and home, and its key in `secrets/<that name>.key`. The entry
keeps its own name, model, effort and rest state. Through a key connection
(`compatible`) or a Codex or Antigravity one it keeps its own `.hansa/claude-{name}` folder;
through a subscription connection it has none: it shares the named entry's login
folder (its `config_dir`, else `~/.claude`), where its session records go too.
Entries on one connection rest together when the connection itself is the
problem (out of credit, a lost login, a rejected key): see [Tasks](tasks.md).
Only one level: the named entry must have no `connection` of its own. Saving is
refused when an entry names itself or a missing entry, also holds a connection
field, or is named by others and removed; a key saved for it is refused (save it
for the named entry), and an old key file of its own is ignored, not deleted.
`hansa explain provider` shows whose connection an entry uses, and which entries
use one.

The page makes such entries; no hand-editing is needed. Providers shows one card
per connection (an entry without `connection`): its kind and fields, the key box
where the kind has a key, the Codex or Antigravity fields and the sign-in note, once. Under it,
**Models** lists a row per entry on that connection, the card's own entry first,
then every entry whose `connection` names it: the entry's name (what lanes and
Status call it), its model and effort, its own Ping, its rest and top-up, and
Remove. **Add a model** under the list asks a name, a model and an effort, and adds
`{"connection": <the card's entry>, "model", "effort"}`; Save adds one typed and
not yet added. The name fields in **Add provider** and **Add a model** show the
name rule and say when a provider already has the name. **Add a model** also
says when the name is already a model on that card. A name repeated among
pending rows is marked as already used on the page when saving. To move a
provider set up separately, use **Remove** on its own card, then use **Add a
model** on the destination card. If a lane uses the provider, the coordinator
must take it off that lane first.
Remove refuses a card's entry while rows name it, naming them, at the Remove
pressed and in the list above; so do the coordinator and lane refusals. The
Status tab keeps one row per entry. In `settings.json` the entries read:

```json
"providers": {
  "kimi":      {"kind": "compatible", "base_url": "https://api.example.com/anthropic", "model": "k2"},
  "kimi-fast": {"connection": "kimi", "model": "k2-turbo", "effort": "low"}
}
```

Blank rest minutes use 30; blank coordinator-alert minutes and compaction
thresholds also use their defaults, shown beside each field. A price's input and
output rates have no default and must be filled in. Mailbox allow-list lines
are trimmed at both ends; whitespace inside an entry is still refused.
Saving an idle compaction threshold at or above the working threshold succeeds
with a warning that compaction will not happen when idle.
Lanes starts with Dispatch control, above the read-only concurrency and disk floor.
It shows whether dispatch is on or paused, including the pause reason. Pause sends
the optional reason immediately; Resume also takes effect immediately. These
buttons work separately from Save settings and preserve all unsaved settings.
The dispatch state loads when Settings opens and after either action. A failed
press shows its error and keeps the displayed state and reason box. The header
still reports when the desk is paused.
The save bar applies to all editable settings groups. On narrow screens its
status sits above two buttons; the compact heading and bar leave room for fields.
Save validation errors name the page's field labels and use its selected language.
The settings reply keeps the English `problems` for terminal callers and older
pages, alongside `problem_details` (a code and values for each problem). A page
that does not recognize a code shows the server's English explanation.
For a pattern in **Forbidden words** that does not compile, the page names the
entry and explains the failure in its selected language; Python's diagnostic
follows unchanged.
In **Settings → Lanes → General**, **Desk name** (`desk_name` in
`settings.json`) lets the principal name the desk in any language, for example
`网店台子`. Saving strips surrounding spaces; only spaces saves an empty name.
It accepts at most 40 characters on one line, without control or Unicode format
characters (including invisible direction overrides and zero-width spaces).
A name containing a saved provider key, push secret or page key is
refused before anything is saved, so a pasted key cannot become a public heading.
Only the principal's save on the page changes it; commands cannot set it.
Settings history records both setting and clearing the name. An older page or
command that omits the field keeps the saved name.

An empty or unset name uses the last two folders of the desk's path, such as
`shop/desk`. A name written by hand is used only if it is a string that passes
the same character and saved-key checks as a save. The folders are used as a
fallback. A saved name of a different type gets an incompatible records line
in `hansa desks` and `hansa menu`.
If settings cannot be parsed, the desk list still shows its server, page address
and counts with the folder-based name. The name is used in alert headers, push titles and groups, the
page's browser title and header, and the first line of `hansa status`.
`hansa desks` and `hansa menu` show both the name and folder, so desks with the
same name remain distinguishable. Changing the name does not rename its folder
or tmux server.

Below it, **Allow changing settings from outside this machine**
(`settings_from_outside`, off by default) decides whether a request that reaches
`hansa serve` from outside this machine may save settings and provider keys,
test alerts or pushes, recognize push addresses, check providers (Ping) and confirm top-ups.
While the switch is off, a request [from outside](#opening-the-page-from-outside-the-machine)
may only read, answer or stop releases, and pause or resume dispatch. Other POST
requests get HTTP 200 with `ok: false`: code `settings_local_only` for settings
and keys, `outside_local_only` for the others, before any action runs. An allowlist
keeps new POST paths closed from outside until explicitly opened; keep this rule
while the switch limits outside actions. The page shows a notice and disables
the corresponding controls, including Ping and top-ups on Status. Those two
stay disabled until the rule is read; a slow settings reply does not hold up Status.
Only the principal's save on the page changes the switch, and settings history
records it.

In Alerts, beside the alert command, **Alert language** (`alert_language`) selects
English (`en`, the default) or Chinese (`zh`). Before it has been saved, the select
prefills from the page's language; alerts stay English until the principal saves
the choice. Only the principal can save it, and settings history records it.
Other values are refused on save; an invalid value in `settings.json` reads as
`en`. A save that omits `alert_language` keeps the saved choice; if it was never
saved, it stays unset and the page still prefills it from its own language. This
keeps an older page or a request for another setting from changing alert language.
A saved language change also applies to alerts still gathering.

Push addresses send alerts to phones and chats through push apps such as Bark.
Add, save and test up to ten entries in **Settings → Alerts → Push addresses**.
Under **Add an address**, paste the whole address from your push app or service.
Leave **Recognize it** selected, or choose a service and follow the service's hint.
Press **Save settings**, then **Send a test push** on the saved entry.
For Bark, copy the address from the app's home screen. To encrypt its pushes,
choose AES-128, AES-192 or AES-256 with mode CBC in Bark, and paste the same
16, 24 or 32 character ASCII key (or its copied example) into the entry's
optional encryption key field. Saved encrypted entries are marked on the page,
in status and in explain; the server and Apple receive ciphertext.
Leaving that field blank or entering only whitespace keeps the saved key.
Typing after pasting an encryption example preserves its lines in the draft,
although the masked field displays them on one line.
See [push-address setup](releases.md#push-addresses-and-services) for the page's
controls, and the [service guide](push-services.md), including
[Bark](push-services.md#bark), for what to paste.

Only the principal's page save adds, changes or removes push addresses. Settings
(`alert_push`) keep metadata; each address is a secret in a separate 0600 file
under the desk's 0700 `secrets/` folder. Services needing an encryption key, signing secret
or access token get the same protection. Hansa removes the keys it knows from
new records and displayed text, and replaces the signature value of a signed
address it shows or records (an AWS, Azure, Google Cloud or GitHub asset
address, or a long `token`, `signature` or `sig` parameter). It reads escaped
slashes (`\/`), ampersands written as `\u0026`, `&amp;`, `&#38;` or `&#x26;`,
percent-encoded parameter names and one percent-encoded address in a query value,
and can miss signatures when parameters are separated by `;`, values are quoted
or follow a space, a colour code interrupts the query, an address spans two
lines or an address is nested more than one level deep. Logs of releases that
ended before this redaction was available keep their original contents, and
`hansa release --show` redacts signatures when it displays them. Status and the
page show a hidden address and each entry's last result. Saving a secret scrubs
the task, request and try files covered by `Desk.scrub` and protects later
merges. The append-only event log
keeps text recorded before hansa knew the key; see the
[redaction limits](releases.md#push-addresses-and-services).

Hansa tries to move an old Bark setting and key to the first push entry,
keeping the on/off choice. A successful move removes the old files and records
the move in settings history. Without a saved key, no entry is added.
If the move is refused, hansa keeps the old setting and key without sending to
it. Status and the page ask the principal to paste and save the Bark address
again in **Settings → Alerts**. See
[Bark upgrade and repair](releases.md#push-addresses-and-services) for the
refusal cases and what a repair removes.

Every enabled entry with an address receives each gathered batch, even with the
alert command blank. Sends run independently. See
[which channels carry one-time release codes](releases.md#which-channels-carry-one-time-release-codes),
[alerts](releases.md#alerts) for gathering, deadlines, levels and failure
records, and the [service guide](push-services.md) for what leaves this machine
and who can read it.

Sandbox alerts explain which runs are held and how they resume in the selected
language, and keep the sandbox's raw diagnostic alongside that explanation.

Prices must be finite numbers, zero or more; zero and decimals are accepted.
NaN, infinity and numbers too large for floating-point calculations are refused;
use a smaller price. A saved file containing such prices also requires repair
before hansa uses it, following [the recovery steps](#reading-and-restoring-settings).

Missing cache-read and five-minute cache-write prices default to 0.1 and 1.25
times the input price. For models whose names start with `claude-`, a missing
`cache_write_1h` is twice the input price, even when `cache_write` is set.
For other models it uses `cache_write` when given, otherwise twice the input
price. An explicit `cache_write_1h` always wins. Usage without a five-minute /
one-hour split is counted as one-hour writes.

After saving, it describes the timing for each kind of setting changed:
prices apply immediately on the next report read, recalculating past usage too;
provider settings apply to new worker/verifier runs, while the coordinator's
session keeps the address, key and login it started with until its next start;
rest minutes apply when a new rest begins, keeping existing rest end times;
not-read rules apply at the next worker, verifier or coordinator start, leaving
running processes' access as it was. For the coordinator's model, provider,
effort, helpers' model and effort and working compaction, the note says when
each reaches the desk's coordinator session, from what the save's answer gives
(see [When the coordinator's settings apply](#when-the-coordinators-settings-apply));
idle compaction reads its threshold at the mod's next decision. Release rules apply at the next relevant task-title,
merge or release check, and alert settings at the next alert check.
The visible not-read warning says that while the list holds an entry containing
`()[]{}*?\`, hansa starts no worker, verifier or coordinator until it is changed here.

`hansa ping [PROVIDER]` sends a tiny request through one provider, or all when
omitted. It requires a [known desk](#starting-the-server-and-the-coordinator-again).
For Claude Code it uses the program recorded by `hansa serve` and says when
that differs from the one the shell would find. Without a recorded program
it uses the shell's.
Provider diagnostics in `hansa ping`, `hansa status` and `hansa explain provider`
show control characters as visible escapes.

The directory marks groups with unsaved edits. The save bar distinguishes edits,
an operation in progress, success and failure; a failed save says that the draft
is still present. Known validation errors link to the relevant field or group,
with field errors shown beside the control. Narrow screens use a horizontal
group directory. Controls have visible keyboard focus, and brief transitions
follow the browser's reduced-motion preference.

Switching between Status, All tasks, Settings and Work and cost, or between settings groups, keeps
unsaved edits. The page marks them and asks the browser to warn before a refresh
or close. Drafts live only in page memory: they do not survive leaving the page.
Save settings writes them; a failed save keeps them. During a save the settings
form is disabled until the saved settings have been reloaded. Discard confirms
before replacing a draft with the desk's latest settings; with no draft it simply
reloads them. If a save meets newer settings, the server refuses it. The page
reloads the latest settings and keeps each top-level setting changed in the principal's
draft, taking the others from the new copy. It names the settings changed
elsewhere and those changed by both using the page's group names in its language,
and shows any problems returned with the new copy alongside the notice. The principal's
draft value is kept for settings changed by both. Typed
keys remain. Nothing is saved until the principal presses Save again. A failed reload keeps
the draft too. Unsaved markers compare values regardless of object key order;
a blank optional field counts as unset. Names typed for a new provider or price
also count as drafts, even before Add. Save settings adds those names just as
Add does. A name Add would refuse keeps its text and shows the same reason on
Save; any later save refusal keeps the added entry available to edit (a new
provider still needs its model). If a save succeeds but its reload fails,
the page says that the save succeeded.

Keys are saved separately with each provider's Save key button. An unsaved key
input stays in memory across page and group switches, and across a settings save;
it is never included in the settings request or put in browser storage. A
confirmed discard clears those inputs too. Keys already saved are unaffected.
Switching a provider's kind to Codex or Antigravity drops its unsaved key input (such a
provider has no key); switching back leaves the input empty.
The eye button shows or hides the current key input without saving or changing it.
Visible notes beside the input explain [storage and use](#where-a-desks-files-are)
before saving. HTTP sends keys without encryption: use HTTPS for remote endpoints
and reserve HTTP for trusted local adapters. The page warns rather than refusing HTTP.
With no draft, returning to Settings refreshes it from the desk. If the principal starts
editing before that reply arrives, the reply leaves their new draft alone.

## Starting the server and the coordinator again

In a terminal, `hansa` alone or `hansa menu` opens the principal's list of all
this account's desks, even from inside a desk or with `--desk` or `HANSA_DESK`.
Nothing starts when it opens. Each row shows the saved desk name, or the last
two folders of its path when no name is set, and the full path,
server state (running, busy, stuck, stopped), whether the coordinator's session
is open, whether dispatch is paused, running tasks and tasks awaiting review,
and releases and to-dos waiting for you. It refreshes every five seconds.
Above the keys, a guide explains the chosen desk's next step and how to attach and return with Ctrl+B then D while the coordinator keeps running; after `s`, a fresh summary gives each desk's result and attach command before waiting for a key.

| Key | Action |
|---|---|
| Up / Down | Choose a desk |
| Space / `a` | Tick this desk / tick all (or untick all) |
| `s` | Start the ticked desks, or the chosen desk if none are ticked; clear ticks afterwards |
| Enter | Enter its recorded tmux session; Ctrl+B then D returns to the menu |
| `w` | Run its own `hansa --desk DIR web`; Ctrl+C returns |
| `x` | Ask for `y`, then stop its server with TERM; its coordinator stays open |
| `p` | Run its own `pause "hansa menu"`, or `resume` when paused |
| `r` | Refresh now |
| `q` / Ctrl+C | Leave; running work stays running |

`s` starts what is stopped, server then coordinator, through each chosen desk's
saved hansa installation; desks not chosen are left alone. `s` and `p` show the
command's output as it comes and wait for a key before returning. Ctrl+C while
a command runs gives it up to five seconds to end by itself before killing it
and returning. A second Ctrl+C during that wait kills it immediately and returns.
Drawing the list runs no tmux command and writes nothing in a desk. Enter uses
`switch-client` inside the same tmux server; for another server it asks you to
detach first and gives the attach command. An attached session can still be
entered from elsewhere. The menu and `hansa coordinator` look for tmux in
the caller's environment first. For a terminal session they can also use
its recorded environment. For a [desktop app session](#desktop-session)
only the caller's environment counts, even if the record names a tmux session.

`x` refuses while tasks, verifications, merge checks, releases or lane tries
run, and lists their kinds and counts. Use `p` to keep new work from starting,
then stop once that work ends. After TERM it waits up to 30 seconds, reports
whether the server stopped, and never sends KILL. The menu shows and skips
desks with missing folders or incompatible records. An empty list explains
`hansa init`. A broken list shows
the same problem as `hansa desks`.

Use `hansa menu --lang zh` or `--lang en` to choose Chinese or English.
Otherwise the first set of `LC_ALL`, `LC_MESSAGES`, `LANG` chooses Chinese if
it starts with `zh`, English otherwise. The screen uses UTF-8. `hansa menu`
requires a terminal on stdin and stdout and refuses agents and Claude Code
sessions; `hansa` alone prints usage in those conditions. Over SSH, `w` first
shows the tunnel command needed on the computer with the browser, using this
desk's page port, then lets the desk's own `web` print its address and key.

For first startup and the alternative without tmux, follow
[Getting started](getting-started.md#create-and-start-the-desk). This section
describes saved starts, port selection and restoring sessions.

Run `hansa up` in a desk, or name it with `hansa --desk DIR up` or `HANSA_DESK`.
If the named folder is not a desk, hansa refuses it and starts nothing.

**This account knows a desk if it is on the account's list or hansa can
confirm that the desk's own server is running.** `hansa init`, `hansa example`
and each server start put the desk on that list. Links and trailing slashes
count as the same folder, as do different capitalizations or Unicode spellings
when the file system treats them as the same.

For an unlisted desk, hansa must be able to confirm that the lock on
`.hansa/serve.lock` is held. The process number in the file is not enough.
The account must own both the `.hansa` folder and the regular file `serve.lock`.
Neither can be a symbolic link, and the file must have only one name.

`hansa up`, `hansa ping`, `hansa coordinator` and `hansa bench` (except
`status` and `off`) require a known desk. A worker's `hansa bench run` sends
its request to the running server's channel without looking up a desk.
If the server is stopped and the list cannot be read, these commands report
the problem and start nothing. If the list goes missing or becomes unreadable
while the server runs, you can still use `hansa ping` and bring the coordinator
back with `hansa up` if hansa can verify the lock as above. If `.hansa` is a
link and you lose the list, restart the server once by hand with `hansa serve`.
New tasks wait while the list is unreadable.

**Running `hansa serve` by hand trusts the whole folder and everything in it.**
Settings, hooks and start records can run commands outside the sandbox.
Even without a start record the server can run the alert command in
`settings.json`. Only if you know where the folder came from, run
`hansa --desk DIR serve` once in your own terminal after moving or restoring
a desk or taking it off the list with `hansa desks --forget`. The server
keeps the coordinator's start record in place for `hansa up`. Check the
list path in the refusal if your shells use different `XDG_STATE_HOME` values.

For this first start hansa checks for a run's `HANSA_TASK` or a Claude Code
session's variables (`CLAUDECODE`, `CLAUDE_PID`, `CLAUDE_CODE_ENTRYPOINT`,
`CLAUDE_CODE_EXECPATH`, `CLAUDE_EFFORT`, `CLAUDE_AGENT_SDK_VERSION`, `AI_AGENT`
or names starting with `CLAUDE_CODE_MESSAGING_`, `CLAUDE_CODE_SESSION_` or
`CLAUDE_CODE_CHILD_`). It refuses the first start when it sees those signs.
Other agents may leave none of them.

On a known desk, `hansa up` starts the server as it last ran, then the
[coordinator's session](#the-coordinators-session) as it last started.
It shows the pid of a running server, even a busy or stuck one. It does not
arrange startup at boot, or stop or restart a running server or session.
Whether a server runs is asked of the lock hansa serve holds; where that lock cannot be
asked, of the process it names. Where the lock names a start time, a lookup of that process
that fails for a reason other than that there is no such process (`EPERM`, `EACCES`, `EIO`,
say) does not make the server stopped, so nothing starts a second server over one hansa
cannot look at: only `ESRCH`, or a start time that reads differently from the saved one,
says it is gone. A lock naming only a number, as older servers wrote it, is still judged by
the server's last round.

Each `hansa serve` start saves `.hansa/serve-start.json`, once its page is
bound (or found its saved port held, below): the absolute path of
its installation's `bin/hansa`, `--host`, `--every`, whether `--port` was given
(and its value if so), and the variables
that were set: `PATH`, `LANG`, every `LC_*` (including `LC_ALL`), `HANSA_CLAUDE`,
`HANSA_TMUX`, `CLAUDE_CONFIG_DIR`, `TMPDIR`, `XDG_RUNTIME_DIR`, `XDG_STATE_HOME`
and `TMUX_TMPDIR`. In tmux it also saves the server and session. A socket in
tmux's own directory is saved by server name (`-L`), so tmux can recreate the
directory after a reboot; a custom socket keeps its path (`-S`). A manual
foreground `hansa serve --port N` works as before and updates this record.
A start that cannot bind the page (a port in use, a mistyped `--host`, a port
the system refuses) leaves the records and the desk list as they were. It
exits with one line giving the host, the port and the system's words, and for
a port in use, how to pick another.
`hansa serve` is the dispatcher and web server that `hansa up` runs.
The command path keeps links to the installation, so switching such a link
makes future starts use the new installation.

`hansa up` checks the server's record and the record of a session it can
restart. It skips the [desktop app session's record](#desktop-session)
because only the app can start that session. It treats session names and
folders literally (tmux itself replaces `:` and `.` with `_` in session names)
and ignores a saved tmux location unless it gives a session name and either
`-L NAME` or `-S PATH`. In the records it checks,
the `bin/hansa` that `serve-start.json` or `coordinator-start.json` names must
be the same file as the running hansa's own, or as one the account's list of
desks names (only a hansa writes that list, each server start and `hansa init`
putting its own installation there, and it lies outside every desk); the claude
a record's saved variables find (`HANSA_CLAUDE`, else the first on its `PATH`,
else `~/.local/bin/claude`) must be the same file as one of: the claude `hansa up`
finds in its own environment, the same way (`HANSA_CLAUDE`, `PATH`, then
`~/.local/bin/claude`); the claude at `~/.local/bin/claude`, even when that
environment names another; or the [Codex adapter](codex.md#desks-set-up-the-old-way)
shipped inside the running hansa or inside an installation on the account's list
(`contrib/codex/bin/claude-or-codex` there, by that path, not by its name); and
the program a session's recorded words name must be that claude, as
`notify-launch` checks it. Otherwise `hansa up` starts nothing, the server
included, and says in one sentence which record names what, for example
`hansa up started nothing on DESK: in .../serve-start.json, the hansa it names
(PATH) is not a hansa installation this account runs (this one, PATH, or one on
the account's list of desks)`. **A replacement folder at a listed path
counts as known too.** These program checks still apply, but cannot vouch
for every command the folder can run. Keep only trusted desks at listed paths.

On a listed desk, `hansa up` from cron (an `@reboot` line), over ssh or after the machine
restarted starts a claude installed at `~/.local/bin/claude` even when that
shell's `PATH` lacks the folder: the server and the session run with the saved
variables. A claude installed anywhere else must be found by the shell that runs
`hansa up`: otherwise it starts nothing and says `the claude its environment
names (PATH) is neither the claude this shell finds (...), nor the one at
~/.local/bin/claude, nor hansa's own Codex adapter: if it is the claude meant,
set PATH or HANSA_CLAUDE in the shell that runs hansa up so that it finds that
claude`. In a crontab, set `PATH` (or `HANSA_CLAUDE`) on the line itself or
above it.

Without `--port`, `hansa serve` tries the port in `.hansa/web-port`, where the
page was last served. If something else holds that port, the server starts
without its page rather than on another port, where a link, bookmark or proxy
kept for the old one would hand the page's key to whatever holds it: tasks still
run, and the start's output, `hansa up`, `hansa status` and (once, if alerts are
set up) the principal's alert say that port N is held and to start it with
`--port N` on purpose; `hansa web` then prints no address. Before any port is
saved, it tries 8765 and then each following port until one binds, says which
was taken, and saves the one it binds in `.hansa/web-port`. The start record
preserves automatic port selection, so `hansa up` follows the same rule. An
explicit `--port N` stays explicit in the start record and fails if N is taken.

`--host` takes this machine's own address only (127.0.0.1, another 127.x
address, `localhost`); any other is refused in one line. To mean it,
write `--host outside:ADDRESS`: the page's key then travels unencrypted, so
that page counts every request as from outside, whatever its `Host` says, and
only shows: it saves no setting or key, answers no release and pauses nothing.
The page listens on one IPv4 address: `localhost` means 127.0.0.1, never
`::1`. Another 127.x address works where the system answers on it (Linux
does; macOS, unless that address is added to its loopback, refuses it and the
start fails). `::1` (or `[::1]`) passes the check but cannot be listened on:
the start fails with the one line above (on Linux, `Address family for
hostname not supported`), and nothing is recorded.
Older records did not distinguish an explicit 8765 from the default: `hansa up`
treats an unmarked record's 8765 as automatic, keeping other recorded ports
explicit. New records distinguish both, including an explicit `--port 8765`.

The record excludes `ANTHROPIC_*`, other key variables, values holding a key
hansa knows when saving, and Claude Code session identity or messaging variables.
Hansa removes the session's identity before recording the start.
See the [redaction limits](releases.md#push-addresses-and-services) for text
recorded before a key was saved.
The restarted server gets only `HOME`, `USER`, `LOGNAME`, `SHELL`, `TERM` and
the recorded variables, plus tmux's own pane variables when in tmux. `USER` and
`LOGNAME` come from the current account's password entry, regardless of the
calling shell's values. `HOME` keeps the shell's value when set. It does
not inherit the other variables from the shell running `hansa up` or from an
existing tmux server.

With tmux installed (found by hansa's usual lookup, including `HANSA_TMUX`),
`hansa up` starts a detached pane in the saved server and session. If that
session already exists, it adds a window there. Without a saved tmux location,
it uses a server named `hansa-<desk folder name>-<hash>` and session `serve`.
The folder name is made safe and limited to 32 characters; the hash is the first
12 hexadecimal characters of SHA-256 of the desk's real path, so the name stays
the same on each start and separates desks with the same folder name. The
coordinator uses this server too, in session `coordinator`, unless a tmux location
was saved. Use the attach command `hansa up` prints for that desk.
The pane command uses `/bin/sh`, regardless of the account's shell.
Output stays in the pane and is also appended to `.hansa/serve.log`.
Without tmux it starts a background process in its own session, with input
from `/dev/null` and output appended to that log. Before either start, a log
over 20 MB moves to `serve.log.1`, replacing the previous backup.

One `hansa up` starts a desk at a time: it holds `.hansa/up.lock` while it
starts the server and the coordinator. A second `hansa up` on the same desk
says another is starting it and waits for that one to finish, then finds the
server running (`server already running (pid N)`) and the coordinator started.

With no saved start, hansa says so and uses the defaults and the current
shell's allowed launch variables. After starting it waits up to eight seconds
for the server's lock and page to be ready, then prints the pid, page port and
tmux attach command (or a command to follow the log). A failed start shows the
log's last lines. On another account's desk, it starts nothing and gives the
command to run as that account, so the server uses that account's tmux and home.

Each server start also adds or updates one entry for its desk in this account's
`$XDG_STATE_HOME/hansa/desks.json`, or `~/.local/state/hansa/desks.json` when
`XDG_STATE_HOME` is unset, empty or relative. That list holds the desk folder,
the absolute hansa command and when it was last listed. If the list cannot be updated, `hansa serve`
warns on stderr and keeps serving; the desk's own start record is still saved.
A list that is there but cannot be used (empty, not JSON, not a JSON list, a
link that leads nowhere, unreadable) is left as it is, with the reason on
stderr: rewriting it would drop the other desks, whose runs wait until the
list is fixed. A missing list is made. If you move a damaged list away,
run `hansa serve` by hand once for each desk to put it back on the list.
Outside any desk, with no `--desk` or `HANSA_DESK`, `hansa up` opens this menu
when stdin and stdout are terminals. Without those terminals, or with
`HANSA_ROLE`, `HANSA_TASK` or Claude Code session variables set, the menu cannot
open: `hansa up` starts nothing and says so, lists the account's desks by folder,
and gives the two forms that work, `hansa --desk DIR up` and `hansa up --all`.
`hansa up --all` visits every listed folder that is still a desk, printing a
block for each; it is refused inside a desk or when `--desk` or `HANSA_DESK`
names one. Each is started by its own installation with
`<saved hansa> --desk <folder> up`. If that installation is missing or too old
to have `up`, nothing starts there and hansa prints the last server command
instead. `hansa init` puts the new desk on this account's list, stopped. If the
list cannot be read or written, init still makes the desk and warns in one line;
its first server start (`hansa serve` by hand in the desk) tries to list it again. With
`init --user`, listing runs as the desk's account, as a server start does.
Each desk's runs are kept from the other listed desks and from the list itself
([sandbox.md](sandbox.md#what-workers-and-verifiers-may-touch)).

`hansa desks` shows this account's whole list from any folder, including inside
a desk. It writes nothing in any desk. Each block gives the name and folder, whether
its server runs (including busy or stuck), the page address without its key,
the running server's recorded hansa version, and counts only. A server without
a matching version record shows `unknown`; a stopped server has no current
version. For example:

```text
desk work/desk-one (/work/desk-one)
  server: running (up); hansa 1.2.3
  page: http://127.0.0.1:8766/
  tasks: 2 running, 3 waiting, 1 waiting for review
  principal: 1 releases, 2 to-dos waiting

desk work/desk-two (/work/desk-two)
  server: not running; hansa unknown
  page: http://127.0.0.1:8765/
  tasks: 0 running, 1 waiting, 0 waiting for review
  principal: 0 releases, 0 to-dos waiting
```

Running and waiting count task records in `running` and `queued` respectively,
including verifications. Review counts `done` tasks, excluding verification
records, as `hansa status` does. Releases count those waiting for approval;
to-dos count open requests. A stopped desk still shows its counts and its last
page address; a desk whose server has never served its page shows
`page: no address: not started` (`address` is `null` in `--json`), since the
default port may be another desk's. Missing or unreadable desk
folders get one line each, and the other desks are still shown. A desk whose
records this hansa cannot read gets its own line, `this hansa cannot read its
records (another hansa version may keep it or a file may be damaged), so from
its own installation run hansa --desk DIR status`. A missing or empty list says
`No desks listed. Make one with: hansa init DIR`.
An unreadable list gives the same reason as `hansa status`. `hansa desks --json`
gives the same facts, including `desk_name` and the full folder in `desk`, in
`desks` and a list-level `problem` string. Each desk without a problem has an
`id` (the 12-hex-character desk ID used in `/d/<id>/`) and a `pass` object
(`{"ok": true}` or `{"ok": false, "why": "..."}`) saying whether this machine's
other desks can reach its page. A page opened with the account key shows this
same list in its header menu ([Switching desks from one page](#switching-desks-from-one-page)). A desk with a problem has only `desk`
and `problem`. Neither format includes task titles, notes, reports, to-do texts,
provider keys, release codes or the page's key.

`hansa desks --forget PATH` takes that one entry off the list, leaving the desk's
folder and files and every other entry as they are. It refuses while that desk's
server runs, saying to stop it first, and says so when `PATH` is not on the
list; both change nothing and exit 1. An entry whose folder is gone can still be
taken off this way (`hansa desks` gives that command beside it), so removing a desk takes three steps: stop its server (`x` in
the menu), `hansa desks --forget DIR`, then delete `DIR`. The lock the list is
written under is the one `hansa serve` takes, so a start and a forget cannot
leave two versions of the list.

### The coordinator's session

Each start of the coordinator's session saves `.hansa/coordinator-start.json`;
the latest start wins. A `hansa coordinator` run that is not an interactive
session (claude's `-p`/`--print`, `-h`/`--help` or `-v`/`--version` before
`--`) saves nothing: it leaves this record, `.hansa/coordinator.json` and the
mod's `start.json` as the interactive start left them, so `hansa up`, `hansa
status` and the page still describe that session.

`hansa coordinator` starts no second interactive session beside a running
one. While the recorded session's process still runs (the same pid, started
at the same time), or a session hansa posts to still runs, it starts nothing
and exits 1, naming that session (pid and name, as `hansa status` does) and
how to reach it: the tmux attach command when its record says it runs in tmux,
else that it does not run in tmux. Once that session has ended, `hansa
coordinator` starts as before. A run that is not interactive (`-p ...`) is not
refused.

- `hansa coordinator [words]` saves hansa's own option (`--clear-daily`), the
  words it gave claude, the folder (the desk), the tmux server and session when
  it runs in tmux, and the launch variables listed above.
- A session hansa did not start (in a folder of its owner's, with its own
  `CLAUDE.md` and memory) saves its start when it runs `hansa notify on`: the
  replay arguments of its claude process (the `CLAUDE_PID` process; read
  through sysctl on macOS, `/proc/PID/cmdline` on Linux), that process's
  folder, the tmux server and session (`TMUX` and `TMUX_PANE` reach the command
  from the session), and the launch variables of the command's own
  environment, which it has from the session. `hansa notify on` then adds one
  line: after a restart, `hansa up` starts this session again in FOLDER with
  COMMAND. Run in the session the record says `hansa coordinator` started (the
  same pid and start time), it saves nothing: that start's record stands.
  `HANSA_ROLE` does not decide this: a desk owner's wrapper script commonly sets
  `HANSA_ROLE=coordinator` on every hansa command, so a session it runs
  `hansa notify on` for is recorded like any other.
- Both save the session's process: its pid with its start time, as hansa tells
  sessions apart.

<a name="desktop-session"></a>

`hansa notify on` also keeps the session's `CLAUDE_CODE_ENTRYPOINT` in the
record (`entrypoint`; a record made before has none). `claude-desktop` is a
session in the Code tab of the Claude desktop app, which starts its own copy of
claude itself. There, hansa's posts reach the session and `hansa status` reads
its status as for a terminal one, but hansa cannot start it again, attach to
it, or give it launch words: it has no turn records (no `Stop` and
`StopFailure` hooks), none of hansa's rules but those of the desk's own
`.claude/settings.json` when its folder is the desk, and not the mod,
`--autocompact` or the daily clear. `hansa notify on` says so in it once;
`hansa status`, `hansa explain notify`, the card's copy, the menu and the
alerts say so too. Once it is gone, `hansa up` starts the server as before but
no coordinator, and exits 1 saying to open the session again in the app (its
folder) and run `hansa notify on` in it if hansa does not post to it. To have
all of the above, run the coordinator in a terminal with `hansa coordinator`.

The record excludes keys hansa knows when saving and the session's identity;
see the [redaction limits](releases.md#push-addresses-and-services).
The words that pick a conversation or give an inbox are left out with their
values: `-c`, `--continue`, `-r`/`--resume`, `--session-id`, `--fork-session` and
`--messaging-socket-path`. So a session started with `--resume <its id>` or
`--session-id <its id>` is recorded, and so is one `hansa up`'s launcher
started (it carries its inbox) when it runs `hansa notify on`: it hears from
hansa already, and running it does no harm.

In their place the record keeps the session's conversation (`conversation`):
its id (the session's id, a UUID) and its transcript's path when known. For
`hansa notify on` it is the id Claude Code gives the commands run in the
session (`CLAUDE_CODE_SESSION_ID`), with the transcript found under that
session's Claude Code folder (`projects/*/<id>.jsonl`); without that variable,
the id given to `--resume` or `--session-id`. For `hansa coordinator` and the
launcher, it is the id their words give with `--resume` or `--session-id`, or
a new conversation (`null`) when no word picks one. Words that pick a
conversation hansa cannot name (`--continue`, `--resume` without an id or with
a name, `--fork-session`) leave it out. From then on the session's hooks keep
it up to date (below), after a `/clear` too, which gives the session a new id.
The id is not a credential; the session's other variables (its inbox, its
token) are never kept. When a word that is kept holds
one of the desk's keys or the session's identity, or the argument list or the
folder cannot be read, no command is saved and the start says why. The record
then holds only that and the session's process, so `hansa up` starts no older
command and says why; only a session already recorded keeps its record when a
later `hansa notify on` cannot read it. As root on an account's desk nothing
is saved: root writes nothing there, and `hansa up` runs as the account.

When recording or replaying a `hansa notify on` start, hansa drops
`--plugin-dir` paths under this desk's mod directory, including deleted
copies. Relative paths are resolved from the session's launch folder. The
launcher makes a fresh copy when the mod can load. Hansa keeps the first
occurrence of each repeated single-value `--allowed-tools` or
`--allowedTools` pair, counting the two spellings separately. External
plugin paths, allow lists with multiple values and words after `--` are
preserved. The first `hansa up` from an older record applies the same cleanup
before launching the session.

Claude Code loads the card (the desk's `CLAUDE.md`) only for a session started
in the desk or below it, or one whose `CLAUDE.md` imports it. So
`hansa notify on` looks at the `CLAUDE.md` and `.claude/CLAUDE.md` in the
recorded folder F and the folders above it for a line `@path` naming the card
(a relative path read from the file's folder). With none, it writes a copy of
the card to `F/.claude/rules/hansa-card.md`, which every Claude Code session
started in F or a folder below it reads at each start; this session reads it
from its next start, and until then `hansa help card` prints the card. Above
the card the copy has hansa's header: hansa wrote it for this desk, rewrites
it, and removes it, so edits to it are lost; and the session was not started
by `hansa coordinator`, so the helpers (scout, reviewer, operator) and the
coordinator's mod are not in it, but for hansa's status line, compaction when
idle, the page's coordinator model and effort, and the helpers' model and effort
for each subagent, when `hansa up` started it,
and where the card says to ask a helper it
makes a task. The header also says the card is for the session that coordinates
that desk, the one hansa posts its notices to, and any other session started
in that folder or below it, such as a worker a script starts or a session for
other work, must ignore it. The card's import of `notes/PROJECT.md` names that file from
the copy's folder when the desk is inside F; with the desk outside F the copy
holds a pointer to the file in its place, and imports nothing. The copy is
always made from hansa's own card, never from the desk's `CLAUDE.md` as it
stands. hansa rewrites the copy at every `hansa notify on` and wherever it
writes the desk's card: at `hansa init`, at each `hansa serve` start (which
brings the desk's card up to hansa's, as `hansa coordinator` does, so a desk
whose coordinator only runs `hansa notify on` gets an upgraded hansa's card and
copy too). `hansa coordinator`'s start instead takes the copy away, as the
session it starts reads the card in the desk and nothing keeps the copy up to
date after it: a copy in a folder that holds the desk it removes (that session
would read both); one in a folder outside the desk it removes when it is still
as hansa last wrote it (hansa records a checksum of each write in
`.hansa/card-copies-written.json`), and says once, before Claude Code starts,
that it removed it and where. An edited copy it neither removes nor rewrites:
it says where the copy is and that it is no longer kept up to date, and
`hansa status` goes on saying so on its `hansa posts to` line while the copy is
there. Nothing else in that folder is touched.
`hansa notify on --no-card` records the session but removes hansa's copy and
keeps the copy off for this desk, including later plain `notify on` and starts
of `hansa serve` or `hansa coordinator`. `hansa notify on --card` turns it back
on and writes the copy as above; the default is on.
`hansa notify off` removes hansa's copies, and `hansa notify on` from another
folder removes the earlier one; only a file with hansa's header for this desk
that git does not track is removed. When F is in a git work tree, hansa adds
the copy's path to that repository's `info/exclude` (`git rev-parse --git-path
info/exclude`), once, and not when git already ignores it; it never writes a
file git tracks, as a copy committed into a project would reach every session
of everyone who clones it. hansa's own runs leave the copy out: each worker
and verifier run lists, for every folder above its checkout, that folder's
`CLAUDE.md` files and `.claude/rules/**` in its `claudeMdExcludes`.

hansa writes no copy, and says why, when a file without its header is at that
path (it is left), when git tracks the path, or when F cannot be written: it
then gives the line to add to F's `CLAUDE.md`: the card's path relative to F
when the desk is inside it (such as `@desk/CLAUDE.md`), else its absolute path,
which Claude Code loads only once imports from outside the folder are allowed
(it asks once at a start: "Allow external CLAUDE.md file imports?"); hansa
never writes that line, the folder being another project's. Nor does it write
a copy when F's `.claude` is the account's Claude Code folder (the home
folder's, or `CLAUDE_CONFIG_DIR`'s) or F holds the home folder: rules there
reach every session of the account. It then gives no line either, as a
`CLAUDE.md` there reaches every session below it, and says to start the
coordinator in a folder of its own or with `hansa coordinator`. A line already
there with the card outside the folder gets the note on external imports, and
no copy. `hansa status` adds a short note to its `hansa posts to` line (with
the copy in place, that the session reads the card from it), and `hansa explain
notify` the full lines. A session `hansa coordinator` started runs in the desk
and is not checked.

After the server, `hansa up` starts nothing when a session hears from hansa,
and names it (pid and name). It starts nothing either when the recorded
session's process still runs (the same pid, started at the same time), even
one that does not hear from hansa: it says to run `hansa notify on` in it,
since a second session would continue the same conversation. A process name
does not find that process: Claude Code's shows its version as its name. A
record whose words hold `-p` or `--print` is not an interactive session:
nothing starts, and `hansa up` says so.

Otherwise it starts the session in tmux: in the recorded tmux server and
session, or, with none recorded, the server `hansa up` uses for the desk's
server and a session `coordinator`; when that session exists, in a new window.
The pane gets the server's clean environment (above), with the recorded
variables, and runs in the recorded folder:

- a `hansa coordinator` record: `<hansa> --desk <desk> coordinator <recorded words> <conversation>`;
- a `hansa notify on` record: the recorded argument list, with `<conversation>`,
  through hansa's launcher (`hansa notify-launch`, not listed in help). The
  launcher starts the follower for its own process, as `hansa coordinator`
  does, records the start again, then execs claude with
  `--messaging-socket-path`, so the session hears from hansa without
  `hansa notify on`. It runs outside the desk and reads none of the desk's
  settings, so the launcher adds deny rules (`launch_rules` in
  `hansa/cli.py`): the desk's push and publish rules (the same list), Read on
  its `secrets/` and `.hansa/`, Edit on each of its files but `notes/` and
  `worktrees/`, by full path, and Read on the logins and keys under the home
  folder, as `hansa coordinator` gives its session. They go into the recorded
  command's own `--disallowedTools` list when it has one; its other options
  stay. A rule Claude Code would split stops the start, as for `hansa
  coordinator`. Not added: the principal's list of what workers may not read
  (it may hold what this session's work reads), the no-edit rules on the lanes'
  repositories and worktrees, and turning off helpers it does not have. A
  session started otherwise has none of these rules until `hansa up` starts
  it; `hansa notify on` and the copy's header say so. The launcher also adds
  the turn hooks below with `--settings '{"hooks": ...}'`, unless the recorded
  words give a `--settings` of their own (then it adds nothing: the two are
  not merged). It puts the page's coordinator `--effort`, and its `--model`
  when the page's coordinator provider is a subscription on the session's own
  login (its `config_dir` names the same folder as the session's
  `CLAUDE_CONFIG_DIR`, a blank one standing for `~/.claude`), ahead of the
  recorded words, each only where the
  recorded words name none of their own (a blank page effort adds nothing), as
  `hansa coordinator` does ([When the coordinator's settings
  apply](#when-the-coordinators-settings-apply)). A recorded command that names
  its own `--model` or `--effort` keeps it; to start on Claude Code's default
  rather than the page's, name it in the recorded command. The record keeps
  those words (`launch_words`), and `hansa notify on`, run in that session
  again, leaves them out of the command it records, as it does the rules and
  `--settings`.

`<conversation>` is the session's own conversation, by the record:

- `--resume <id>` when the record names it, unless its transcript's path is
  known and the file is not there (a path hansa cannot look at counts as
  there);
- nothing, a new conversation, when the record says the session had none (it
  started without picking one and no turn of it ended: it was never typed
  into) or its transcript is gone. Claude Code refuses `--resume` of an id
  whose conversation is gone ("No conversation found with session ID"), and
  `--continue` would pick whatever conversation is there;
- `--continue`, the most recent conversation in that folder, for a record that
  does not name one: one written by an older hansa, until the session's next
  turn records its id, or a start with words hansa cannot name. hansa's own
  `claude -p` runs (`hansa ping`) use a temporary folder, so they leave none
  there.

A prompt given on the recorded command line is given again.

With no record on a new desk, as after `hansa init`, it starts `hansa
coordinator` in the desk, without `--continue`, and says that the first start
in a folder asks whether to trust it: attach and answer. A desk is new when no
coordinator ever ran on it: `hansa coordinator` never prepared it (no
`.hansa/coordinator.json`), nothing is under `.hansa/followers/`, and no task
was added from a Claude Code session (a task records the session that added
it). Tasks added by hand from a shell, as the guide's `hansa add` before tmux
was installed, do not count. A desk that is new only until its first task from a
session is not one from before hansa recorded starts: hansa tells the two apart
by `.hansa/starts-recorded.json`, which `hansa init` writes, and which the first
task from a session writes on a desk that was still new until then. There
`hansa up` starts nothing, since that session may be the coordinator, and it and
`hansa status` say that no coordinator's session is recorded for this desk yet,
and how to record one: start it with `hansa coordinator`, or run `hansa notify
on` in the session that coordinates. With no record on any other desk, it starts nothing:
that desk had a coordinator before hansa recorded its start, maybe a session
in another folder that ran `hansa notify on`, and a fresh `hansa coordinator`
would be a second coordinator, in the wrong folder, with a new conversation.
It says that the start is not recorded yet, and what to do: start the
coordinator as before and run `hansa notify on` in it, or start it with
`hansa coordinator`; from then on `hansa up` starts it again. After a start, it waits
three seconds and prints that the session started, a `conversation:` line
saying whether it resumed the coordinator's own conversation (and its id),
started a new one (and why), or continued the folder's most recent one, and
the attach command (`tmux -L NAME attach -t '=SESSION'`, or `tmux attach -t
'=SESSION'` for tmux's default server). Only a pane tmux says is there and not
dead counts as running: for a pane that ended and closed, tmux answers with
nothing and exits 0. Only a start that ends at once leaves a file: when the
pane's command ends within a minute of its start, the pane writes its last
screen, up to 100 lines as they were shown (not redacted), to
`.hansa/coordinator-pane.txt` (`tmux capture-pane`) before it closes. A session
that ran longer and then ended writes none, so its conversation is not left on
disk; `hansa up` removes the file before each start. So when the pane ended,
`hansa up` says `coordinator failed to start:`, prints the last lines of that
file (Claude Code's own words, such as a missing `claude` or a conversation not
found), with the command to run by hand, and exits 1. When that start resumed
the coordinator's conversation by its id, it also gives the command that starts
the same session with a new conversation, to use when Claude Code says no
conversation was found with that id. Without tmux it starts no coordinator, and prints the
command to run in a terminal of one's own. On another account's desk it starts
nothing, as for the server. While no session hears from hansa, `hansa status`
says in one line that `hansa up` starts the session again, and how, or why it
does not, including a start not recorded yet and what to do about it, and a
recorded folder that is not there.

`hansa status` shows what the coordinator's session is doing on the line after
`hansa posts to`: at work, idle, or waiting for an answer in its own window,
with the local time it began. The follower looks the status up in
`claude agents --json` at most once a minute, even without an alert channel or
anything waiting.
A missing session name has its own lookup after 5 seconds, retrying after 15
seconds and then doubling the wait up to 5 minutes; those retries do not change
the status lookup's clock. At work and waiting count from the first look that
saw that stretch; idle uses the last
turn's end when recorded, otherwise its first idle look. A session in `shell`
is shown as idle because it has finished posted work; it still does not qualify
for the idle review alert. Alert thresholds and the waiting they count do not
change; continuous status looks can notice idle up to one look earlier than
when status was checked only for alerts.

The follower saves this observation in its existing whole-file record under
`.hansa/followers/` with its next feed, without extra writes between looks.
`hansa status --json` and the page's status data give `coordinator_session` with
`name`, `status` (`busy`, `idle`, `waiting`), `since` and `seen` (Unix times).
With several listening sessions it describes the first with a fresh observation,
in the same order as `hansa posts to`. The field and line are absent when no live
session is posted to, the lookup failed or no longer lists the session, or its
last observation is older than three minutes. The page's display is separate.
An unavailable observation does not change which sessions `hansa posts to` lists
or when their followers count as live.

#### From the desktop app or another device

Type `/remote-control` in the coordinator's terminal, then open the session in the Claude app. hansa neither starts nor
uses Claude Code's Remote Control and works without it. The same process keeps its deny rules, turn hooks, mod and
`--autocompact`, stays in `claude agents --json` and gets hansa's posts. App messages join a running turn or start one if idle.
Posts wait while the dialog is open. `hansa status` shows “waiting for an answer in its own window” when its follower sees `waiting`.

Claude Code's documentation says you can answer permission prompts and questions, interrupt and run `/compact`, `/clear`
and `/model`, but cannot run `/plugin`, `/resume` or `!` shell commands. The `/clear` hook works the same from the app.
Claude Code's documentation says Anthropic's servers carry and keep the conversation while connected. You choose whether to connect.

Claude Code's documentation says you need a claude.ai subscription sign-in directly with Anthropic. An API key,
another provider's address or `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` prevents connection. For compatible providers,
`hansa coordinator` sets the switch to `1` and sets `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN`. For subscriptions
it supplies none of the three and uses `CLAUDE_CONFIG_DIR` for a custom folder. `notify-launch` inherits `hansa up`'s
filtered environment, which keeps a saved `CLAUDE_CONFIG_DIR` and omits the switch, address and token.

Claude Code's documentation says you can use `--remote-control` at launch or `remoteControlAtStartup` in your user
settings (project settings cannot enable it). `hansa coordinator --remote-control` passes the flag to Claude Code.
`hansa up` keeps the flag from the saved command. Claude Code's documentation says the entry goes offline when the
process stops and Claude Code reconnects to that entry on `--resume` of the same conversation.

**Do not move the coordinator's session into the app.** Claude Code's documentation says `/desktop` in the terminal or
`/resume` in the app after closing the terminal continues in a process the app starts. It loses hansa's launch-time
deny rules, turn hooks, mod and `--autocompact`. With that terminal launch still recorded, hansa sees the session as gone.
`hansa up` can resume its conversation in tmux while the app has it open. Use Remote Control. See [a session started in the app](#desktop-session).

### How each of the coordinator's turns ended

When the API keeps failing, Claude Code retries, then ends the turn with an API
error and sits idle. So that this can be noticed, `hansa coordinator` and the
launcher give the session two hooks, `Stop` (a turn ended normally) and
`StopFailure` (an API error ended it), each running hansa's own
`bin/hansa --desk <desk> coordinator-turn --pid <N>` (not listed in help). `N`
is the pid of the process that execs claude, so the session's pid. The hooks
are not async: a turn may end right after another, and each record counts on
the one before it; the command takes about a third of a second.

`coordinator-turn` writes `.hansa/coordinator-turns/<N>.json`, whole, in one
rename, without the desk's lock:

    {"at": <time>, "ok": true|false, "error": <type>|null, "fails": <failures in a row>,
     "failed_since": <time of the first of them>|null, "last_ok": <time of the last ok turn>|null}

`error` is Claude Code's error type (`rate_limit`, `overloaded`,
`authentication_failed`, ... `unknown`); a type not on its list is kept as
`unknown`. Nothing else of the hook's input is kept there: not the last
message, the error's details, the transcript's path, the folder or the
session's id. The same command also runs as a `SessionStart` hook after a
`/clear` (matcher `clear`; `hansa coordinator`'s own `coordinator-cleared`
hook runs there too). On each of the three it keeps the conversation the
session runs, the session's id (a UUID) and the transcript's path from the
hook's input, in the start record (`.hansa/coordinator-start.json`,
`conversation`), when that record is of this session (pid `N`, started when
the record says) and the conversation changed; that is what `hansa up`
resumes. A turn's end only fills in the transcript of the conversation the
record names; only the `SessionStart` after a `/clear` gives it a new id, and
only with a transcript beside the recorded one's.

Both hooks act only for the session they run in: `N` must be an ancestor
process of the command and the coordinator's session the start record names
(`coordinator-cleared` looks for that session among its ancestors), and a
`Stop` or `StopFailure` input must name the conversation that record names.
Input not in the shape Claude Code gives (the event, the session's id, the
transcript's absolute path) or any other call writes nothing and exits 1 with
one line; other problems write nothing and exit 0. As root on an account's
desk, root checks the ancestry and passes only the event and the
error type to the account's hansa, which writes the turn's record; root keeps
no start record. `hansa serve` removes, as it starts,
the records of sessions whose process is gone (`up.sweep_turns`); it leaves
alone any file there whose name is not a pid's record (`<pid>.json`, the pid
plain digits from 1 to 4194304), and the sweep never stops the server.
Records are keyed by pid alone, so before it execs claude, `hansa coordinator`
or the launcher removes any record for its own pid, the one it gives the hook:
a dead session's record is never the new one's (as root on an account's desk,
the account's hansa removes it).

`hansa notify on`, in a session the launcher started, leaves that `--settings`
out of what it records, as it leaves out the deny rules, and keeps it in the
record as `launch_settings`; so a session started, recorded again and started
again carries one copy. `hansa status` says, after its `hansa posts to` line,
whether that session's turns are recorded, by the record of how it started
(`.hansa/coordinator-start.json`, when it is of that same session: the same pid
and start time). `hansa coordinator` and the launcher write `"turn_hooks": true`
in it when they gave the session the hooks, and status says recorded only then.
A start record without it is of a session started before hansa gave its
sessions these hooks (hansa updated while it ran): not recorded, until its next
start by `hansa coordinator` or `hansa up`. A session started by hand and
recorded with `hansa notify on` is not recorded until `hansa up` starts it; one
whose command gives a `--settings` of its own is not.

## A desk's files

### Reading and restoring settings

If an existing `settings.json` cannot be read as a UTF-8 JSON object, commands
that need it refuse and the page shows recovery instructions (API: HTTP 503,
`code: settings_unavailable`). Settings saves leave the file untouched. Stop
`hansa serve`, keep a copy of that file, then restore a known-good copy from
your own backup, or repair the JSON and its read permissions. Keep the desk's
task folders and the original lane names; restoring the settings does not
rewrite tasks. Restart the server and reload the page after repair. Recovery
is manual: the page does not replace the file or create a backup. A missing
settings file still uses the defaults, as when creating a desk. These checks
keep hansa from acting on incomplete settings and remain necessary while
settings are stored in this file.

### Repairing a task's record

A `tasks/<id>/meta.json` that is there but holds no JSON object (a full disk, a
crash of the machine or an edit by hand) may belong to a task that still runs.
Until it is repaired, `hansa serve` starts nothing in the lane the task held by
the last good copy of the record this server read. When it has no such copy, as
after a restart, it starts nothing new on the desk: no task, verification, try,
merge check or release. Until then it also queues no verification by itself
(`--verify`) and gives no notice about tasks queued with `--after`, on the whole
desk. With a copy, only tasks that follow the broken one wait, without a notice;
the others go on. Other work that already runs goes on. The broken task's
own end, time limit and cancellation wait for its record.

`hansa status` and one post to the coordinator name the file (event
`task_record_broken`). Commands on that task, `hansa lane remove` and a change of
a lane's base refuse; other tasks and lanes stay readable. Repair the JSON or
put back a good copy from your own backup: the next round goes on from what it
says, without a restart. A copy from before the task started says `queued`, and
hansa would start the task again in the worktree where its worker may still
write: put such a copy back only once that worker has ended. A record that is missing altogether counts as no task,
so move a task's folder away only once you know that nothing of it still runs.
A file the server cannot read at all (its permissions, say, or bytes that are
not UTF-8) stops each round until it can be read.

### Where a desk's files are

The desk's files are under its directory; see the top of [`hansa/desk.py`](../hansa/desk.py).
When listing tasks, hansa ignores files directly in `tasks/`, such as Finder's `.DS_Store`.
The account's desk list lives outside it, as described [above](#starting-the-server-and-the-coordinator-again).

Each round of `hansa serve` lists the task folders and checks each `meta.json`.
The dispatcher reuses a record only if the file's device, inode, size, modification
time and change time still match. It reuses no record read within two seconds of
a change, since the file's clock may give two writes the same time. Changes made
from the command line or the page appear in the next round. Both read task
records from disk, as do decisions made under the desk lock.

A write that fails leaves the previous file, with its permissions, and no temporary file.
The [settings history](concepts.md#settings-history) is kept separately in
`.hansa/settings-history.jsonl`; keep it when copying or restoring the desk.
The event log is only appended to. Readers skip a damaged line, and the next event starts
on a line of its own. Keys live
in `secrets/` (mode 0700), in files with mode 0600; the OS account running hansa
can read them. The worker or adapter receives the selected key in its environment
for requests to the configured provider endpoint; a local adapter controls how
it uses that key.
Saved values are not returned to the page. hansa replaces a known key with
`[key of <provider>]` wherever it would otherwise show, and refuses to merge a
change that holds one. Earlier event-log entries are not rewritten when a key
is saved; see the [redaction limits](releases.md#push-addresses-and-services).
The coordinator's permission rules are hansa's: they are
in the desk's `.claude/settings.json` and come up to date whenever the
coordinator starts. `hansa status` says in one line when the latest start
record is `hansa coordinator`'s and the file's hansa command rules differ from
this version's, with what to do: after the recorded session ends, `hansa
coordinator` or `hansa up` refreshes the file. A later start recorded by `hansa
notify on` or started by `hansa up` through its launcher refreshes nothing, and
reads the file only when it runs in the desk, so the line is not shown for it,
nor for a desk with no start record. The principal's own rules go in
`.claude/settings.local.json`.
The coordinator creates and edits files under the desk's `notes/` without
asking (its plan and findings; how it keeps them short is at the end of
[The daily clear](#the-daily-clear)); everything else it edits asks as before,
and the closed files stay closed.
The principal can read these files in [Notes on the web page](#notes-on-the-web-page),
including archived files on request; that view never edits or archives them.
Pictures a worker or a verifier kept for the principal are in `tasks/<id>/pictures/`:
the coordinator's session may read them (its Read tool is denied only `secrets/` and
`.hansa/`), and no worker or verifier may, as for the rest of `tasks/`. See
[Pictures a run keeps](tasks.md#pictures-a-run-keeps).

The project's own rules (how it builds, what may never go out, who decides what)
go in the desk's `notes/PROJECT.md`. The card imports it with a line of its own,
`@notes/PROJECT.md` (Claude Code's import syntax for memory files), so Claude Code
loads it with the card at every start, after `/clear` and after compaction, and the
import survives every card refresh. `hansa init` makes the file once, holding only
an HTML comment that says what it is for (Claude Code drops such comments, so it
costs nothing until something is written there); after that hansa rewrites it
only when the coordinator asks, with `hansa notes archive PROJECT.md HEADING`. A
missing file loads nothing and stops nothing. The coordinator and the principal keep it; the
coordinator edits it without asking, as anything under `notes/`. Workers do not
see it: rules for a lane's workers go in its standing instructions. `hansa status` shows its size,
and calls it long past 8 KB: it is part of the conversation's first message, so
every turn rereads it, and 8 KB (some 2,000 tokens) is about the 200 lines Claude
Code advises a memory file to stay under.

The coordinator's session does not load the claude.ai connectors of the Claude
account it logs in with (Claude Code's `disableClaudeAiConnectors`): a connector
is a way to publish outside the machine, and it adds its tools to every turn.
MCP servers set up on the machine stay. hansa also turns off Claude Code's
guessed next message in the coordinator's input box (prompt suggestions); in a
tmux capture without colors that grey guess looked typed. With an older
Claude Code, where a grey line still shows there, the principal should not press
Enter on what looks like an empty box: it may send the guess as if they wrote it.

### Other accounts on the machine

No other account on the machine may read a desk's files, hold them, or plant a
desk for hansa to find:

- `hansa init`, in a new folder or an empty one that existed, and every start of
  `hansa serve` make the desk's folder 0700. hansa's own files at the desk's top
  (`settings.json`, `events.jsonl`, `asks.json`, `CLAUDE.md` and the rest) and in
  `.hansa/` are made 0600; at `hansa serve`'s start, existing ones are brought to
  0600 and the folders right inside `.hansa/` to 0700. That is bounded: the lanes'
  worktrees and repositories, and what lies deeper in `.hansa/`, keep their modes
  (`.hansa/` itself is 0700, so no other account can reach them).
- A desk folder that belongs to another account cannot be made so: `hansa init`
  warns, `hansa serve` says it at its start and starts anyway, and `hansa status`
  keeps saying it in one line.
- On a volume that does not keep file modes (some network or external disks),
  the folder stays as the volume shows it: `hansa serve` says so at its start and
  goes on, and `hansa status` keeps one line, `the desk's folder ... is open to
  other accounts (mode ...)`. Other accounts may then read the desk; move it to a
  volume that keeps modes if that matters.
- Writes to `events.jsonl` are guarded by `.hansa/events.lock`, a file no other
  account can open, so none can stall them by holding a lock on the log. Older
  hansa locked the log itself. Across an upgrade, while an older `hansa serve` still
  runs beside newer commands, a newer writer also takes that old lock when it comes
  free within half a second, so an older and a newer process never write at once.
  An older hansa holds it for one line; one held longer is taken to be another
  account's (which opened the log before the desk became 0700), and the newer
  writer then writes without it, trying it only once for each later event.
  Restart `hansa serve` after an upgrade, as for any other change.
- A desk found by walking up from the current folder that belongs to another
  account is not taken: hansa says `the desk at PATH belongs to another account,
  so hansa did not take it; if it is meant, name it with --desk PATH`. A desk named
  with `--desk` or `HANSA_DESK`, or on the account's list of desks, is taken as
  before, and so is root's own use of an ordinary account's desk on a Linux server
  ([linux-root](linux-server.md#the-coordinator-as-root-the-desk-as-an-ordinary-account)).
- The desk's own page key, `.hansa/web-token`, is brought to 0600 when this account owns
  it. When another account owns it, `hansa serve` refuses to start and says to
  remove the file and start `hansa serve` again for a new key.
- The account's list of desks (`desks.json`) and its lock are 0600.
- The `account-web-token` file beside `desks.json` is 0600 and holds a key that
  opens the page of every desk on the account and is closed to agents.

### A folder inside a desk

A Claude Code session may write in its desk's `notes/` without asking, and a
worker may write in its lane's worktree. Either could make a folder there with
`settings.json`, `tasks/` and `lanes/` that looks like a desk with ticks and
records of its own.
So, inside a Claude Code session (its Bash tool, a helper's, the `!` prefix) or
a run hansa started (a worker, a setup, a check), a folder that lies inside
another desk (its `notes/`, `worktrees/`, a lane's worktree, anywhere below its
top) is not a desk: hansa refuses it for every command, whether it is found from
the current folder, named with `--desk` or by `HANSA_DESK`, in one sentence:
`PATH lies inside the desk at OUTER, so hansa does not take it as a desk of its
own from a Claude Code session or a run; nothing was done`. `hansa init DIR` and
`hansa example DIR` make no desk there either. The outer desk itself, and a desk
elsewhere, are taken as before.

- A folder in the outer desk's `.hansa/tmp` is not held by it: there hansa makes
  the temporary folder of each of a lane's commands on Linux, so a lane's check
  that runs hansa's own tests makes its desks there. Neither a session nor a
  worker writes there (the session's rules deny reading and editing `.hansa/`;
  every run's sandbox hides it), and no variable of the caller's changes this.
- From the principal's own terminal (none of the session's variables, no
  `HANSA_TASK`), and when root's hansa hands a command to the desk's account, a
  desk inside another desk is taken as before: `hansa init` only warns of it.
- A desk inside a lane's repository is not inside another desk, and is taken as
  before.

This rule may go when a desk's settings carry the principal's signature.

### Where a desk's files grow

| What | Where | How big |
|---|---|---|
| A task's text, record, report and result | `tasks/<id>/task.md`, `meta.json`, `result.md`, `run.json` | a few KB to some tens of KB each; kept whole |
| What a task's processes printed | `tasks/<id>/run.err` (the worker's errors), `setup.log`, `check.log`, `merge-check.log`, `merge-setup.log`, `merge-check.err` | about 4 MiB per saved log, taken from both ends |
| A lane's last try | `lanes/<lane>/try.log`, `merge-check-try.log` | at most 4 MB per step (its first and last 2 MB), replaced by the next try |
| The event log | `events.jsonl` | a few hundred bytes per event, append-only (except when a provider's safety check stops a run: that run's left-running command lines are replaced with process ids in place, padded with spaces); never trimmed |
| Server output from `hansa up` | `.hansa/serve.log`, `serve.log.1` | the log rotates on the next start when over 20 MB; one backup |
| A release's output | `.hansa/releases/<id>.log` | whatever its command prints; kept |
| A running task's output | `.hansa/runs/<id>/` | grows with whatever its commands print. Published into `tasks/<id>/` when it ends, or set aside if blocked |
| A blocked run's output | `.hansa/blocked/` | grows only when runs are blocked. hansa never removes it. The principal may delete a run's folder once the matter is settled. |
| Pictures a run kept for the principal | `tasks/<id>/pictures/` (mode 0700), one folder per task or verification | at most 8 pictures of at most 2 MB each per run, so up to 16 MB a run; kept, never trimmed; grows with every run that leaves some (see [Pictures a run keeps](tasks.md#pictures-a-run-keeps)) |
| Each lane's worktree | `worktrees/<lane>/` | the repository's checkout, and what builds leave in it (see [Free space](#free-space)) |
| The bench's system image | `.hansa/bench-image/` | about 340 MB: one image, the one the [bench](bench.md) recipe names; kept between rebuilds, replaced when the recipe names another |
| A worker run's temporary folder | `/tmp/hansa-<id>-...` | what the worker's commands put there; removed when the run ends |
| A lane command's TMPDIR, on Linux | `.hansa/tmp/hansa-check-...` | what a setup's, check's, merge check's or try's build writes there; removed when the command ends |

Once a day `hansa serve` cuts merged tasks' passed setup, check and merge check logs over 289 KB to their
first 32 KB and last 256 KB, with a line counting the bytes cut. Failed logs wait 30 days; other logs of
tasks ended (merged, cancelled, failed, replaced, blocked) or left at done that long, and ended releases' logs that
old, keep their last 256 KB, under a line saying when and how big they were. Task cuts appear in the record
and `hansa show`, release cuts only in the event. The daily trim cuts each log at most once. Text, records,
reports, results, the event log and all other logs stay whole.

## Backing up and moving a desk

Back up repositories as ordinary git repositories, branches included. First `hansa pause "backup"`, wait
until `hansa status` shows nothing running, and quit the coordinator's session. There is no `hansa stop`: stop the server
with `x` in `hansa menu`, Ctrl-C, or `kill PID`.

Copy the desk with `cp -a` or `tar -p`: `secrets/` must stay mode 0700, its files 0600, and hansa does not repair them.
Copy everything (settings, `tasks/`, `events.jsonl`, `asks.json`, `notes/`, `lanes/`, `PAUSED`, `.claude/`) except
`worktrees/`, which hansa remakes, and `.hansa/`. From `.hansa/` keep `releases.json`, `releases/`, `attachments/`,
`alerts.json`, `providers.json`, `settings-history.jsonl`, `gaps.json`, `intent/` and `claude-*/`; hansa rebuilds the rest.
`gaps.json` holds notes added with `hansa gaps add` and their marks.
The [intent records](tasks.md#goals-and-product-decisions) keep goals and decisions,
including their reasons, replacements and outcomes.
To keep the coordinator's launch options for a move, also keep
`.hansa/coordinator-start.json`. Check its program paths and environment
before starting the desk at its new location.

### Bringing the desk to another machine

On the new machine, install the tools, run `hansa doctor`. Logins are per machine: run `claude auth login`. The
coordinator's conversation stays behind. Changed paths: `hansa lane set` cannot change `repo`; cancel or close the
lane's tasks, then `hansa lane remove L`, then `hansa lane add L --repo NEW_PATH`, then queue the tasks again
([a lane's repository moved or renamed](#a-lanes-repository-moved-or-renamed)); check `write`, `env` and `config_dir`.
A copied repository needs `git worktree prune`.

After moving, copying or restoring a desk, even at a new path on the same
machine, start it only if you trust the folder. Run `hansa --desk DIR serve`
once by hand in your own terminal to list it for this account. Leave it running
and use `hansa --desk DIR up` in another terminal to bring back the recorded
coordinator, subject to the [usual checks](#starting-the-server-and-the-coordinator-again).
If you left its record behind, start a new session with `hansa --desk DIR coordinator`.
Use `hansa up` in the desk for later starts. Run `hansa lane try L` per lane,
then `hansa resume`. Check that `hansa status` and `hansa desks` show your tasks and requests.

## Hearing from hansa

When `hansa serve` starts, it repairs a task end saved just before the server stopped without writing
its event. This includes verifications, task checks and merge checks: the usual follower then posts
the end, and the event list and review alerts can see it. Recovery keeps the saved end time and
fields, and leaves existing end events alone, including on a second restart. If an automatic
verification could not be queued, recovery restores the refusal notice once, even after the task's
check event was recorded. A queued task's recorded cancellation already counts as its end; recovery
adds no separate end event. Merge records and their events share the saved timestamp; recovery also
recognizes older merges' rounded event times. To keep startup quick, it reads the last MiB of the log
as it stood before startup, plus events appended since, and checks saved ends from the hour before
that tail's newest event, or later. A stop of any length
does not move this window; startup events cannot move it either. The scan follows the log's byte
order, so an older repaired timestamp cannot hide ends already recorded. It does not recreate
missing task-added events or release ends. This repair is needed while saving an end and appending
its event are separate writes; it can go when both become one durable operation.

hansa posts to the coordinator's Claude Code session through the session's
inbox (a local socket every interactive session listens on) when something
needs the coordinator: a task ended (after hansa's own check), failed, was
cancelled, stopped at its ceiling or could not start; a lane whose tasks wait,
not failed, because the machine or the lane cannot start them (once for each lane
and reason; [Task states](tasks.md#task-states)); a verification's verdict;
a merge check ended; the principal answered a release; a release ended
(done, or failed with its exit code and last lines) or became void; a provider
an open request names became ready when it was not as the request was made
(once, looked at on a key or settings save, a `hansa ping`, or its rest after a usage
limit running out; the request may be done: if it is, the coordinator closes it
with `hansa ask --close N "<outcome>"`); `hansa serve` stopped, or, still running,
finished no round for 5 minutes (busy or stuck), and then that it runs again;
srt not running; free space went under the floor (`hansa disk-floor`), and then
that it is back over it. A server busy for less than that is not news, and
nothing the coordinator did itself and saw is posted to it.
Time the machine sleeps does not count toward a server being busy or stuck.
A cancellation reason in a post shows control characters as visible escapes.

A provider starting a timed rest (usage limit, rejected key or lost login) is
posted when queued tasks have no provider ready in their eligible lanes. Hansa
posts after the run's final task state or the provider check is saved, so a task
returned to the queue is included along with tasks waiting in other lanes. The
line names the provider, reason, rest end time and up to five waiting task IDs,
then the count of any more. A task still running on that provider when the
post is made returns to the queue later and no second post names it, so the
line then ends `· tasks still running on NAME may join them: hansa status`.
It goes to the desk's coordinator sessions, with
the provider as its subject; it does not alert the principal. Moving on to a
ready provider stays quiet. The same reason stays quiet until a worker run on
that provider finishes instead of returning to wait; this survives a server
restart and prevents a fresh post every fixed rest interval. Credit rests and
provider-ready posts keep their own events and behavior.

Each message is a `[hansa]` header line with the desk, then a bullet line per
event, only the latest for each task or subject; a task's line carries `next:`,
other lines only when one applies; events seconds apart come in one message, and past 10 lines the
newest 10 are shown whole, the older ones before them on one line, each as its subject and what happened
(`- 4 earlier: t0001 done; t0002 failed; ...`). A byte in a line that is not UTF-8 (a title given as
`$'caf\xe9'`) is posted as U+FFFD. A follower does the posting: a small
background process per session and desk, which reads the event log from where it
left off and ends when the session's process does; one that starts after
another ended first posts what was missed meanwhile, as it is now. A `hansa
serve` stop missed meanwhile is told only while the server is still not
running; when it runs again by then, that line is left out, and a busy or stuck
server is left to the follower's own checks. `hansa notify on` returns once its
new follower has its place in the log, not merely once the follower runs, so
an event logged after it returns (a task ending a moment later) is posted; if
the follower has not taken its place within 60 seconds, the command says so and
names the follower's log.

If the session's inbox refuses a post, the follower keeps the lines until a post succeeds. It tries every two
seconds for up to a minute, then gathers new events and tries again with only the latest line per task or subject.
A startup summary also waits until posted before it counts as caught up. If the session's process ends first,
the next follower's catch-up includes what was not posted. While it tries, the follower stays live: `hansa notify`
and `hansa status` still show the session as heard.

A session restarted in place (Claude Code's `/restart`, as after an update) keeps its process but gets a new
inbox, and the old one is gone. The follower cannot learn the new one: it keeps the lines. A failed batch that
ended with no such file records the old path, and `hansa status` says the inbox is gone (no such file) and to run
`hansa notify on` from that session as soon as a live follower has recorded that batch: before the coordinator
alert's minutes, and with alerts off too. The `coordinator` alert says the same line when those minutes pass with
work waiting. Run from the session, `hansa notify on` stops the follower that posts to the old inbox and starts
one for the new, which first posts what the old one could not.

Which session hears what: a task or request goes to the session that made it
(`hansa add`, `retry`, `verify`, `merge` and `ask` record it) while
that session has a follower; otherwise to every session hansa posts to, as do
desk-wide events. A queued task cancelled or a finished task closed (`hansa cancel`,
`hansa close`) is posted like a task that ended, but not to the session whose command
made it. A session started with `hansa coordinator` or `hansa up` is posted to by itself;
any other session runs `hansa notify on` once (`hansa notify off` stops it).
`hansa notify` lists the sessions hansa posts to, and `hansa explain notify`
says all of this.

While hansa posts to a session, that session does not keep `hansa wait`
running in the background; `hansa wait` is for a session hansa does not post
to. It waits for tasks only; open to-dos do not keep it waiting. With no tasks
to watch, it returns at once, saying there is nothing to wait for. With no IDs, it watches all queued,
running and merging tasks. When dispatch is paused or under a disk or memory floor, it returns
with the reason only if every watched task is queued; it still waits for running and merging
tasks, even alongside queued tasks. It checks these conditions while waiting. If `hansa serve`
is not running, it returns at once with the command to start that desk.
A follower started while the server is down posts that fact once, with the same start command.
That startup notice does not count as a post, an inbox refusal or waiting work for the principal's
coordinator alerts; task posts and later server-stop notices keep their usual alert timing.
Since hansa posts when a task, a verification or a merge ends and when the
principal answers a release, the coordinator needs no scheduled wakeups and no polling to
find out: it ends its turn and waits. Each wakeup or poll is a turn that rereads
the whole conversation, and costs that much even when it finds nothing to do.

These lines come from hansa, not from the principal, and approve nothing. A
session whose Claude Code settings hold or refuse messages from other sessions
(`crossSessionInbound`) does not get them; only the principal can change that.

The principal's `coordinator` alerts cover sessions that cannot hear hansa,
including refused inbox posts, waits on a permission dialog or question,
untouched review work and repeated API errors. The page sets the delays;
`hansa status` shows cases that still hold. The follower can repost unhandled
messages after an API error in a turn hansa started. See [alerts](releases.md#alerts)
for the cases, timing, recovery notices and rules for reposting.

### The principal's to-dos

The coordinator records what only the principal can do with
`hansa ask "<what>" [--why "<why only the principal can do it>"] [--holds [--task T]]`.
On its own, `--holds` records that work waits on the to-do. With `--task T`,
it also prevents T from merging until the principal has answered and the
coordinator closes the to-do with their answer. Use this when the principal
needs to see a change before it lands. No flag overrides the
hold. It covers T, its earlier attempts and every retry in the same chain,
including fresh retries and restored parents. Hansa checks for a hold before
starting a queued merge check and again before landing the change.
Closing or cancelling a task leaves its to-do open. Several to-dos can hold
the same task. Record the principal's answer to each before requesting its merge again. Dispatch
continues whether or not the to-do names a task.

A missing to-do record means there are no to-dos. If the file exists but
cannot be read, `hansa merge` and `hansa status` name the file. Its to-dos
hold nothing, and `hansa ask "<what>"` names the file and leaves it alone.
If the hold check cannot read a task record in a retry chain, it names the
file and stops following that chain there. Links through the readable part
of the chain still hold the merge.
The principal answers in the conversation. The coordinator closes the item with
`hansa ask --close N "<outcome>"`; an outcome is required. Workers and verifications
cannot close to-dos. Releases still take the principal's yes or no on the page.
An empty to-do is refused.

`hansa ask` with nothing after it lists the open to-dos in full, oldest first:
each one's number, whether work waits on it, when it was asked and by whom, its
goal, its whole text and why only the principal can do it. A linked to-do
names the task it was recorded for and says it holds that task and its retries.
`hansa ask --closed` lists the closed ones with their outcomes, newest closed
first, twenty at a time; `--page N` shows the next twenty. `hansa status` keeps
one line for each open to-do, cut at 100 characters, marked
`(work waits on it)` when it was recorded with `--holds`. A linked to-do also
names the task whose merge it holds. The task's row names the to-do number.
`hansa ask` shows each item in full, including the task it holds or held.
Requests answered on the page in an older version stay closed with their answers;
those answers are not posted to the coordinator.

### The daily clear

A coordinator's session can run for days. Each time its context fills, Claude
Code compacts it into a summary; the next compaction summarizes that summary
again together with everything since. The summary keeps growing, the session
starts each stretch heavier, compaction comes sooner, and early detail drifts.
`hansa coordinator --clear-daily HH-HH` (such as `04-09`) clears the session
once a day while it is idle, so it starts again from the desk's state, not from
a summary of summaries. Automatic compaction keeps a full session going; it does
not do what the daily clear does.

It is off by default. hansa hands the window (local time; `22-03` runs past
midnight) to its mod, for that start only, and the mod clears the session as
`/clear` does, once in each window, when the session has been idle for 5
minutes: no turn (hansa's posts and anyone's messages start one) and no
background work waiting. It skips the window the session started in. Inside the window
idle compaction waits for the clear. Without the mod there is no daily clear,
and the start says why.

After any clear, the session is shown `hansa status`, and hansa records when.
`hansa status` and the page show the window and the last clear, and warn once
two windows have ended since without one; the session started as root on an
account's desk records no clear, so there the last clear is not known.

When the session recorded for `hansa up` is one that ran `hansa notify on`
(kind `notify`), `hansa status` and the page instead say in one line that it was
started outside `hansa coordinator`, so the coordinator's mod and the daily
clear are not in it. They do not describe the earlier coordinator's start or
show its daily clear for this session. They also omit the coordinator's compaction
line: neither the mod's idle setting nor the `--autocompact` option passed by
`hansa coordinator` reaches this session through `hansa up`.

So the coordinator keeps what must survive in the desk (tasks, requests, and
its notes under `notes/`), not only in the conversation. It keeps the notes file
it rereads each time it picks the work up short, since each reading costs it:
the current work and open items only. It moves finished rounds to another file
there that it does not reread, without asking the principal and without typing
them out again, with `hansa notes archive FILE HEADING` (to `notes/archive/FILE`
unless `--to` names another); `hansa notes` lists the files with their sizes and
headings. HEADING must be a heading's whole text: when none matches whole, nothing
moves and the headings that start so are listed, so running it twice never takes
`Round 10` after `Round 1`. One archive runs at a time on a desk: a second waits
until the first has written both files, and a crash between the two writes leaves
the section in both files, never in neither. It does not `mv`, `cp` or `sed` them: a shell command there asks.

### Compaction

`hansa coordinator` loads hansa's mod, a Claude Code plugin, into the coordinator's session only (workers,
verifications never get it; a session `hansa up` starts through its launcher gets its
[status line](#the-status-line), its idle compaction, below, and the page's coordinator model and effort, but no daily
clear). The principal sets two values on
the page, next to the coordinator's model and effort; the coordinator cannot change them:

- **Compact when idle at** (default 400,000 tokens): once a turn has ended with an answer and the session is idle
  (no turn running, and the last `Stop` listed no background tasks and no session crons), the mod compacts after 60
  seconds with no new turn, while the whole context is still in the prompt cache.
- **Compact while working at** (default 550,000 tokens): Claude Code's own auto-compact, given as `--autocompact`.

Both take 100,000 to 1,000,000 tokens, and the first must be below the second: at or above it, idle compaction would
never come, so a save that sets that is refused (a pair saved before this rule still loads, and other changes still
save beside it). A new turn cancels the wait; after a compact (done, skipped or refused) the
mod asks again only after a new turn. It reads the first in the desk's settings file at each decision (a turn or a
wait ends): a missing value is its default, a file it cannot read or parse means no idle compact. The second applies
from the next start: Claude Code reads `--autocompact` once, when the session starts. The mod needs Claude Code 2.1.306 or later, and `--autocompact` 2.1.290 or later; `--autocompact`
is given whenever Claude Code is new enough, whether or not the mod loads. On a Claude Code older than 2.1.306 the
start says that hansa did not load the coordinator's mod, with the version, 2.1.306 and `claude update`. When hansa skips it, the start, `hansa status` and
the page say why. A session whose settings turn hooks off runs without the mod's rules, and hansa cannot see that;
Claude Code's own auto-compact still applies to it.

A session `hansa up` starts through its launcher (`hansa notify-launch`, for a session recorded with `hansa notify
on`) compacts when idle at the same **compact when idle at**: the launcher hands the mod the desk's settings file, as
`hansa coordinator` does, and the mod reads it there at each decision. It gets no `--autocompact` (`hansa up` starts
the recorded command as it was, but for the page's model and effort) and no daily clear. `hansa status` says so for
such a session; for one only recorded with `hansa notify on`, which has no mod, it says it has neither and that the
page's compaction setting does not reach it. **Compact while working at** reaches neither kind, after a restart too;
the page's coordinator model and effort reach the launcher's session as they reach `hansa coordinator`'s
([When the coordinator's settings apply](#when-the-coordinators-settings-apply)).

#### When the coordinator's settings apply

In a session `hansa coordinator` started with the mod loaded, the start records in the mod's `start.json` what the
session started with and what the page held for the coordinator then. When a turn of the main conversation starts,
the mod reads the page's coordinator settings once, and sends on that turn's model requests only what the page
changed since the start, so a `--model` or `--effort` the person gave holds until the page changes:

- the page's effort, from the next turn; a cleared effort waits for the next start (Claude Code's own default cannot
  be sent);
- the page's model (its provider's, when the page leaves it blank), from the next turn, when the page's provider is
  the session's own or a subscription on the same login; another provider is another endpoint, key or login, which
  the process got at its start, so that waits for the next start.

Two subscriptions are on the same login when their `config_dir`s name the same folder, by the words alone: a blank
one is `~/.claude`, a leading `~` is the session's home folder, and `.`, `..` and repeated or trailing `/`s do not
count, so `''`, `~/.claude` and the home folder's `.claude` written out in full, with or without a trailing `/`, are
one login, and so is a session whose `CLAUDE_CONFIG_DIR` is any of them. A folder that is a symbolic link to another
is another login: the mod has no file system of its own to resolve it with, so hansa does not resolve it either. The
launcher, the mod, `hansa status`, `hansa explain` and the note after a save all compare logins this way (the mod
gets the session's home folder from the start, as `HANSA_MOD_HOME`), so they agree on whether a change of model is
sent.

The helpers' model and effort hold for every subagent of the session the mod is in, `hansa coordinator`'s or one
`hansa up` started from a recorded command: the three helpers, and any other, such as a general-purpose one, Explore
or a fork. On each model request of a subagent the mod reads the settings file and sends the page's **Helpers'
effort** as it is then, whatever effort the request carries, also one the Agent call named, so a change holds from
the next request. A level the model does not take, or a model that takes no effort, is left to Claude Code exactly
as the coordinator's effort is: the mod sends the level and adds no limit or message of its own. When a subagent is
started and its Agent call names no model, the mod starts it on the page's **Helpers' model**; a model the call names
stands, and a resumed agent keeps its own. A blank effort or model leaves the subagent as Claude Code starts it, the
main conversation's requests are not touched, and the status line shows only the main conversation's. A session
started before this hansa runs the mod it started with, which gives subagents nothing, until its next start.

The helper definitions in the desk's `.claude/agents/` carry the helpers' values too, for a session without the mod
and for a blank value: a save rewrites them (where a start put them), and Claude Code uses them for the next helper
it starts. When the save could not rewrite them (the event `helpers_unrefreshed`), the save still stands, and the note
after it, `hansa status` and `hansa explain` say that the definitions wait for the next start, and why. **Compact while working at** waits for the next start; the
idle threshold is read at each decision.

A session `hansa up` starts from a command recorded with `hansa notify on` goes through its launcher, which applies
the same rule. At the start it puts the page's `--effort`, and its `--model` when the page's coordinator provider is
a subscription on the session's own login, ahead of the recorded words that name none of their own, so a recorded
`--model` or `--effort` still wins at the start; it records what the session started with and what the page held
then, and hands both to the mod. From then on the mod sends the page's changes from the next turn, as above: the
effort always (a cleared one waits for the next start), the model only while the page's provider is a subscription on
the session's own login. A provider on another login or an API endpoint is not sent, at a restart by `hansa up`
either: it applies once `hansa coordinator` starts the session on that provider. `/model` or `/effort` typed in the
session holds until the page changes, as in `hansa coordinator`'s session. The working threshold does not reach it
(the launcher gives no `--autocompact`). The helpers' model and effort reach its subagents through the mod, as
above; the helper definitions reach it only if it uses the desk's `.claude/agents/`.

A session recorded with `hansa notify on` but started some other way has no mod: the page's coordinator model,
provider and effort and the working threshold do not reach it while it runs. The model and effort reach it once
`hansa up` starts it again (Claude Code 2.1.306 or later, for the mod) or `hansa coordinator` starts it; the working
threshold, once `hansa coordinator` does.

A session the launcher started with the mod but without handing the mod any of the page's coordinator values has the
mod (its status line and idle compaction) but the mod sends none of the page's changes: the launcher of an older
hansa handed over none, and this one hands over none when the page's coordinator model or effort, at the start, is
one hansa does not accept (written into the settings file by hand). The page's coordinator model, provider and effort
reach it once `hansa up` starts it again while the page holds values hansa accepts (Claude Code 2.1.306 or later), or
`hansa coordinator` starts it; the working threshold, once `hansa coordinator` does. `hansa status`, `hansa explain`
and the page's note after a save say so.

`hansa status` says, for the desk's session, whether the page's coordinator settings are as at its start, which
change applies from the next turn and which waits for the next start (for the launcher's session, for `hansa
coordinator`); the page's note after a save says the same; `hansa explain` says it too, with the
helpers' model and effort. hansa cannot see what the mod sent (the mod writes no file): the status line under the
session's prompt shows the model and effort each request went out with, so the person at the terminal can see
whether a change took. That the requests honour what the mod sends was checked in Claude Code's test kit on versions
2.1.332 to 2.1.334; no older version could be tried. Typing `/model` or `/effort` with a value in the session, or
`/autocompact` with one, saves the account's default for later sessions too: change these on the page.

A subagent's request carries, before the mod changes it, the effort Claude Code works out for that subagent's model
(as Claude Code 2.1.336's code reads, not seen on a live request): none when the model takes no effort; otherwise
the effort in force (the session's, the Agent call's or the agent definition's), else the model's default, lowered
to `high` when the model does not take `max` or `xhigh`. The mod sends the page's level over it, and Claude Code applies the same rule to
that level.

The mod's copy is under `.hansa/coordinator-mod/` in the desk, or
`~/.hansa/coordinator-mod/<hash>/` for root on another account's desk.
Every missing folder hansa makes on that path is 0700, as are folders inside
the copy. The follower's own `~/.hansa/followers/<hash>/` uses the same
rule, so starting it first leaves the mod's enclosing folders private.
Existing modes stay unchanged. To keep another account from changing the
code loaded into the session, hansa refuses the mod if its folder or an
enclosing folder belongs to another ordinary account, or is writable by
group or others without the sticky bit. When this account owns a writable
folder, the reason adds `; run chmod go-w <folder>`, with the path shell-quoted;
the start, `hansa status` and the page show that reason. For another account's
folder, the refusal stays as it was. Repair the permissions and start the
coordinator again to load the mod.

Below **compact when idle at**, what compacts an idle session is Claude Code's own idle compaction (Claude Code
2.1.299 or later): a conversation of 200,000 tokens or more left idle about 54 minutes is compacted before its
one-hour prompt cache lapses. `"idleCompaction": false` in Claude Code's settings, or its `/config`, turns it off.
hansa neither sets nor reads it.

### The status line

hansa's mod pins one line of hansa's own under the prompt of the coordinator's session, with Claude Code's
`$.ui.status`, so whoever watches that terminal sees the desk's state at a glance. Only the person at the terminal
sees it: it is not in the conversation, and the model never reads it. It sits beside Claude Code's own pinned notices
and leaves the `statusLine` command in a person's own settings as it is: hansa passes no `statusLine` and changes no
settings file.

```
hansa shop/desk · Opus 5.5 max · waiting for you: releases 1, to-dos 2 · running 2 · queued 1 · review 1 · 24 h $38 · page http://127.0.0.1:8765/
hansa 网店台子 · Opus 5.5 max · 后台没在跑（5 分钟没更新）
```

In order, each item only when it is not zero:

- `hansa` and the desk's name, as alerts give it;
- the session's model, as `/model` shows it, or the page's model when the mod sent it on the latest model request,
  and the effort of that request as it went out (before the first, the `--effort` the start gave, if any): so a
  change of the coordinator's model or effort on the page shows here from the next turn when it applies
  ([When the coordinator's settings apply](#when-the-coordinators-settings-apply));
- what is wrong: dispatch paused, free space or memory under its floor, the coordinator's turns ending in API
  errors and since when, the last push to an alert channel failed (by service: `bark`, or `command` for the alert
  command), no alert channel set up;
- what waits for the principal: releases waiting for their yes, open to-dos;
- the work: running (merge checks too), queued, waiting for review, failed in the last 24 hours; `idle` when nothing
  runs or waits in the queue. Beside the running tasks, what else runs, two at most and then how many more:
  `release #1 running` (its command), `release #1: check running` (its watch, the check after the push),
  `lane a: try running` (`hansa lane try`); while one of these runs, the line does not say `idle`;
- the workers' worth in the last 24 hours, as `hansa status` gives it, rounded to dollars;
- the page's address, as `hansa status` gives it, without its key. The key approves releases and the coordinator can
  read its own terminal, so it is never on the line: `hansa web`, run in a terminal of the principal's own, prints
  the full link.

The figures come from `statusline.json` in the desk's folder, which `hansa serve` writes at each round: counts and
short words only, and the time it was written; never a release's one-time code, a known key, a push address, the page's
token, or a task's title or text. See the [redaction limits](releases.md#push-addresses-and-services).
It is outside `.hansa/` and `secrets/`, which the session is denied Read on, so the
mod reads it whether or not Claude Code holds a mod's file reads to those rules; the session may read it (it holds
nothing `hansa status` does not show) but not change it. The mod reads it again every 15 seconds and when a turn
ends. When it is older than two minutes, the line says only that `hansa serve` is not running (or its rounds are
stuck), and for how many minutes it has not written; when it is missing, that `hansa serve` is not running and has
written nothing yet, with no minutes. The words are in the principal's alert language
(`alert_language`, English or Chinese, on the page).

A session `hansa up` starts through its launcher (one recorded with `hansa notify on`) gets the line too,
[idle compaction](#compaction) at the desk's **compact when idle at**, and the page's coordinator model and effort
([When the coordinator's settings apply](#when-the-coordinators-settings-apply)), and the helpers' model and effort for
each of its subagents; the daily clear and the guard that keeps the desk's helpers to subagents stay with sessions
`hansa coordinator` starts. Its deny rules and turn hooks are
as before.

The line comes with the mod: both need Claude Code 2.1.306 or later, the oldest release checked to have what the
mod's hooks use (an event the engine does not know would keep the whole mod from loading). On an older one neither
`hansa coordinator` nor the launcher loads the mod or prepares a copy of it, and the start says that hansa did not
load the coordinator's mod, why, and to run `claude update`.

## Merge checks

A dedicated merge lane keeps long merge checks off busy task lanes. Checks
still take a concurrency slot and can gather compatible queued merges into a
batch. See [merging](tasks.md#merging-the-merge-check-and-conflicts) for setup,
batch limits, individual checks after a batch fails, and concurrency advice.

`hansa lane set V verify_for x y` reserves V for verifications of the listed lanes; `none` unsets it.
They must share V's repository; none may be V, a merge lane or a verify lane. V cannot be a merge lane.
Ordinary work queued or running prevents setting it. Every settings save checks these rules to prevent
misrouting; unset `verify_for` before giving V ordinary work. Removing a lane removes its list entries;
`--like` copies `verify_for`. Merge lanes' served-lane lists exclude verify lanes, which never merge.

## Free space

Desks run builds and tests many times a day, and a full disk breaks everything on the machine, the desk's own
records among them. So `hansa serve` keeps a floor of free space. Each round it looks at the free space of each
volume it and its runs write on: the desk's folder, each lane's repository and worktree, the folder worker runs get
their temporary folders in (`/tmp`) and its own TMPDIR (where the setups', checks' and tries' are made; on Linux
their own TMPDIR is in the desk's `.hansa/tmp`, on the desk's volume, which is named as a place too). While any
of them has less free than the floor, it starts no new task, verification, try, merge or merge check, or release. What already runs goes on, a running task's check and a resumed worker among it. It says why:

- `hansa status` has a line naming the volume, the places on it, its free space and the floor (`DISK LOW: ...`),
  and always one with the free space of the desk's volume and the floor, also when nothing is under it;
- the page shows the same in its status line, and the floor next to the free space under Settings, Lanes, General;
- `hansa explain server` lists each volume with its free space;
- a queued task, merge or release says it waits for space;
- the coordinator's session is told once when a volume goes under the floor and once when all are back over it,
  and every alert channel set up for the principal receives one disk alert (the command gets `HANSA_ALERT_KIND=disk`).

It starts again by itself once every volume has the floor and 1 GB more free, so that it does not stop and start
at every round around the line. A release asked meanwhile waits, approved, and goes once there is space.

If a write fails anyway (a full disk, for example), `hansa serve` goes on, and still stops runs that are
cancelled or over their time limit. Free space: once writes work again, it records the ends it kept, a run
stopped at its limit as timed out. After a restart, a check's end is found without running the check again;
a worker's exit code that could not be recorded stays unknown, as before.

If serve restarts before it can save a failed start's record, ordinary recovery applies: the stopped process is gone, workers and verifications return to the queue, checks and merge checks run again, releases are recorded as lost and tries end.

If a write fails just after git has merged, set work aside or committed, hansa's record or message may not
show what git did: git is right, and `hansa git L log` shows it.

The floor holds for each volume by its own size. A volume smaller than four times the floor has a quarter of its
size as its floor: on a Linux server that mounts `/tmp` as a tmpfs (systemd's default size is half the memory), an
8 GB machine has a 3.9 GB `/tmp`, which under the default floor of 10 GB holds back only under about 1 GB free,
not always. The margin it needs before `hansa serve` starts again is scaled with it, to no more than a quarter of
that volume's floor (about 0.1 GB there). A volume of four times the floor or more (40 GB under the default) keeps
the floor as set, and so does a volume whose total size is not known. Where a volume's floor is not the setting,
the `DISK LOW` line, what a queued task, merge or release says, `hansa explain server` and the page give the one
that applies to it (`floor 1.0 GB for this 3.9 GB volume`), and say how much each volume needs before it starts
again.

Each place is looked at on its own. One that cannot be looked at (a lane's repository in a folder the account
cannot read, say) is left out, and only it: the others are measured and hold as before, and `hansa status`, the
page and `hansa explain server` say which place cannot be looked at, since when and why, and that the free space
of its volume is not known and holds nothing back. If the look fails as a whole, `hansa serve` holds nothing back
while it fails, and `hansa status` says so with what the last look that worked measured and when, rather than a
`DISK LOW` that no longer holds. Either is an event (`disk_look_failed`, and `disk_look_ok` once it can look again)
when it changes, not each round, and the coordinator's session hears it.

The floor is the coordinator's, as concurrency is: `hansa disk-floor` shows it with the free space of the desk's
volume, `hansa disk-floor 20` sets it to 20 GB (default 10; 0 turns it off for every volume). It is one number:
a small volume's own floor follows from it, as above. The page shows it and cannot change it.

Memory has a floor too, guarding against starting more work while memory runs low. `hansa memory-floor [GB]`
shows or sets it (coordinator only; default 2; 0 disables). Machines smaller than four times the floor use a
quarter of their memory. Each round reads macOS `kern.memorystatus_level` percent of `hw.memsize`, or Linux
`MemAvailable`. The same starts wait; running work continues. Starts resume at the floor plus 1 GB.
Status shows available memory, the floor and `MEMORY LOW:`; explain server and waiting tasks say why.
`memory_low`/`memory_ok` notify the coordinator once, without principal alerts. Failed readings hold nothing
back, recorded and shown like disk failures; `memory_look_failed`/`memory_look_ok` report changes only.

Free space rather than lower the floor. A lane whose builds leave large outputs in its worktree (`target/`,
`build/`, `node_modules/`, a compiler's cache), or fill a cache of its own (a Maven or pip cache on its write
list), should clean them in its setup, which runs before each task: `mvn -q clean` or `rm -rf build`, or a cache
pruned past a size, keeps the worktree from growing with every task.
