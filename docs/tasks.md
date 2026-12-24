# How a task runs

Time limits and resumes, retries after a dropped connection or a provider's usage limit, a check's output,
effort, merging, what work costs, and the states a task goes through. The
[README](../README.md#how-it-works) has the overview of a task's life.

Use the exact task id printed by hansa: lowercase `t` followed by digits, such as
`t0001`. Every command taking a task id rejects paths, trailing slashes and other
spellings before reading the task. This prevents an id from reading another
folder or appearing differently in merge commits and events; keep this check
while task files are stored by id. If only case or zero padding differs from an
existing task, the refusal suggests its id without selecting it for you.

`hansa status`, `hansa show ID` and the page show replies, idle minutes and the last note while a worker runs.
Claude Code's session record wins; otherwise hansa reads `progress/<session-id>.json` in the provider's Claude
home (`.hansa/claude-<provider>` for compatible, Codex and Antigravity providers): `{"replies": 3, "last": 1790000000, "note": "Checking tests."}`.
`last` is epoch seconds. Missing, unreadable or malformed progress means no reply yet. Notes are redacted and
cut to 160 characters. Codex counts commands and file changes as replies. Antigravity counts `agy`'s tool steps
apart from `command_status` polls.

## Goals and product decisions

Record each goal the principal gives and each product decision as said. Hansa keeps the records;
the coordinator supplies the text, reason and who took the decision. After a clear or compaction,
read `hansa goal list` and `hansa goal show G` before going on. `hansa help intent-records` prints
this section.

The principal's page has a read-only [Goals tab](desk.md#status-work-and-cost-on-the-web-page)
with the same counts, decisions, evidence and lifetime cost.

| Command | What it records or shows |
|---|---|
| `hansa goal add "<title>" [--why "<what the principal asked, in their words>"]` | a new open goal; prints its id (`g1`, `g2`, …) as the first word, then the title and reason it recorded |
| `hansa goal list [--all] [--json]` | one line per open goal: id, title, task counts, merged chains missing evidence, released chains and open to-do count; `--all` includes done and dropped goals with their outcome |
| `hansa goal show G [--all] [--json]` | the goal, current decisions newest first (reason, who, time, task), replaced decisions naming their replacement, latest task in each retry chain, newest first, with state, rounds and evidence, total cost and rounds, and open to-dos; merged or closed tasks older than the newest twenty are counted in one line, and `--all` lists them. Times are local, in the form `hansa status` uses |
| `hansa cost --by goal [--days N \| --since "YYYY-MM-DD HH:MM"]` | tokens and worth per goal in the same window as `hansa cost`; tasks without a goal and coordinator/helper usage are under `(no goal)` |
| `hansa goal done G "<outcome>"` | ends an open goal as done, keeping its outcome; with tasks still queued, running or waiting for review, or to-dos still open under it, it ends all the same and lists them |
| `hansa goal drop G "<why>"` | ends an open goal as dropped, keeping the reason; lists open work the same way |
| `hansa goal reopen G "<why>"` | opens a done or dropped goal again; the earlier outcome stays on record, and `goal show` lists the end and the reopening, with its reason, under `history:` |
| `hansa goal tie G ID [ID ...]` | ties existing tasks (`t0001`) and to-dos (`#1` or `1`) to an open goal, whatever state they are in, moving them from another goal if they had one; a task moves with its retry chain, follow-ups and verifications. One new entry records what moved and from where, and `goal show` lists it under `history:` in both goals. Ids already tied to G are left as they are; an unknown id refuses the whole tie |
| `hansa decide "<decision>" --why "<reason>" [--goal G] [--by principal\|coordinator\|assumption] [--task T] [--replaces D]...` | a decision; prints its id (`d1`, `d2`, …) as the first word, then the decision, who took it, its goal or that it is tied to none, and any decisions it replaces; `--by` defaults to `coordinator`; `assumption` means still to be confirmed |
| `hansa decisions [--goal G] [--grep TEXT] [--all]` | current decisions newest first; `--all` includes replaced ones; `--grep` matches decision or reason, ignoring case |
| `hansa add "<task>" --goal G` | queues a task tied to the goal; `hansa retry` and `hansa verify`, including automatic verification, keep its goal |
| `hansa ask "<what>" --goal G` | ties a new principal to-do to the goal; closing it removes it from the goal's open to-dos |

Every record is a new entry: a reopening or a tie never rewrites an earlier one. A goal's
`history:` in `goal show` appears once it has been reopened or had work tied to it or moved away.
An invalid task reference in `goal tie` keeps the task-id guidance and spelling suggestion,
when available, and reminds you that a to-do is given as `#1` or `1`.

Task counts use the latest task in each retry chain: queued/running, waiting for review (`done`
or `merging`), merged and failed. A merged task stays a chain of its own, with its merge, releases
and evidence; a follow-up sent on top of it is a new chain, `(retry of ID)` in its title, counting
only its own rounds. A follow-up cancelled before it started counts as one cancelled chain and
leaves the task it was sent back from as it was.
Cancelled tasks stay in `show` but do not add to these counts.
Verifications appear as verifications of their task, without counting the product work twice.
Closed tasks and verifications have `(closed)` beside their state in `goal show`: a closed
failed task reads `cancelled (closed)`, and a closed failed verification reads `failed (closed)`.
`hansa status` shows at most five open goals with the task and to-do counts and points to `hansa goal list`
for the rest. With no goals it adds no goal lines. Ended goals remain readable with `show`,
`list --all` and `decisions --goal G`.

Under each chain, `goal show` adds the evidence recorded for its latest task:

- `check:` passed, failed or could not run, from the lane's check after that task; `not run yet`
  while the task is queued or running; `not run` when it ended without one on a lane that has a
  check; `none` when its lane has no check.
- `verification:` holds, holds with notes (printed as `holds, with notes`), does not hold,
  unsure, running (including queued), or none; it names the verification task when present.
- `merge:` merged after its merge check, merged without one, merged despite a failed check
  or verdict, or not merged. A lane check and a merge check are distinct evidence.
- `release #N: TARGET · STATE` for each release whose outgoing commits include the merge,
  including releases from another lane or base. One release can appear under several chains.
  Pending and failed releases stay visible; only a `done` release makes the chain count as
  released in `goal list`. With none, it prints `releases: none`.
- For merged chains only, `missing:` repeats the merge's saved unverified note, and names
  any recorded merge despite a failed check or verdict or merge not checked. Older tasks
  without a saved note use the same `unverified_note` rule as `hansa merge`, including its
  exemption for text-only changes and its explanation of earlier retry verdicts.
  `missing: nothing` means none of those notes or marks applies; it does not imply a release
  happened or a separate merge check was needed. `goal list` counts each merged chain with
  any such note once as `merged missing evidence`.

Release links use the saved outgoing commit list, not just the release's tip commit. When
that list was capped, hansa reads the recorded commit range from the repository; if that
history is no longer available, it can only link the commits still in the saved list.
These views read evidence; they do not change what the merge gate checks.

The final `cost:` line is the goal's lifetime token count and dollar worth, including every
run of its tasks, follow-ups and verifications, with unpriced tokens called out. `rounds:`
is the sum of its chains' rounds; verifications add no chains or rounds. An empty goal has
zero cost and rounds. `cost --by goal` uses the usual prices, `--days` (default 7), `--since`
(also accepts `HH:MM`) and `--json`. Its rows add up to the ordinary cost total for that
window, including coordinator and helper usage in `(no goal)`; a desk without goals has
only that row.

`goal show --json` returns the goal record plus `decisions`, `chains`, `verifications`,
`todos`, `cost` and `rounds`. A decision's `replaces` is an empty string, one decision id,
or an array of ids when it replaces several. Each chain carries its latest task's id, title, state, lane,
rounds, check, verification and verification task id, merge description and commit, merge
marks, releases (id, lane, target, state, commit and times), and `missing`: `null` before
merging, an empty list when nothing is missing, otherwise a list of the same notes printed
as text. `goal list --json` returns an array of goal records with `counts`: `active`,
`review`, `merged`, `missing`, `released`, `failed` and `todos`; `--all` keeps its usual meaning.

An explicit `--goal G` on `hansa add`, `hansa ask` or `hansa decide` requires an open goal.
Retries and verifications, including automatic verification, keep their task's goal even when
the goal is done or dropped. `--task` requires an existing task.
Repeat `--replaces D` to replace several current decisions with one new decision, for example
`--replaces d5 --replaces d7`. Each id counts once and the original decisions stay on record.
An unknown or already replaced id refuses the whole request and the message names the id and why.
Without `--goal`, the new decision keeps their shared goal, even if it has ended, or stays untied
if all the replaced decisions were untied. Give `--goal G` if their goals differ or only some have a goal.
An explicit `--goal G` always ties the new decision to that open goal.
These reference checks prevent recording new work under a missing or ended goal or overwriting a change
of mind; they remain needed while these commands accept references.

The append-only entries live under `.hansa/intent/`, separate from `notes/`. Each new goal,
decision, goal ending and decision replacement is a new entry, published atomically under the desk
lock; earlier entries are unchanged. Hansa supplies the time and writing session, as for tasks.
Text holding a known provider key is refused before anything is recorded, to keep keys out of
the record; this check remains needed while the coordinator can supply text. Goals and decisions
are internal records and do not undergo the release word scan. Goal evidence is read from
existing task, merge and release records; reports and checks remain on their tasks.

## Time limits, and work left running in the background

New lanes stop at 200 turns or 240 minutes; saved lanes keep their limits.
Change them with `hansa lane set L max_turns N` and `hansa lane set L timeout_min N`.
Each worker and verifier is told its turn ceiling and total time limit, including the local clock time it counts
from. The time includes lane setup and, for a worker, the check after it ends. Claude Code counts turns, Codex
counts commands and file changes, and Antigravity counts tool steps apart from `command_status` polls.
`hansa add --max-turns N` sets a task's turn ceiling (1 or more). A follow-up keeps
that ceiling; `hansa retry ID "..." --max-turns N` overrides it. Without a task
ceiling, each run uses its lane's current limit.

`hansa show ID` lists the task's supplied goal (id and title), turn ceiling, model
and effort together on one `task options:` line. Options left to the lane or
provider defaults are omitted; the run's own line still shows what it actually used.

On Claude Code, hansa continues a worker or verifier stopped at either ceiling once in its own session to
write its report. hansa stops what the run left running, as at any run's end, then resumes the session
with a note saying which limit it reached, for at most 10 turns and 10 minutes of its own (fixed, not a setting;
the lane's time limit no longer counts then). That answer is the task's report, but the task still fails, its
error naming the ceiling and saying the report was written after the stop: a run that did not finish is never
checked or merged as if it had. A verification whose answer ends with a verdict ends with that verdict, and
`hansa show` (the verification's and its task's) and the post say it was written after the stop at the ceiling
of N minutes or N turns; without a verdict it fails, with the answer as its report. While it writes, `hansa
status`, `hansa show ID` and the page (the lane's row and the task's own page) say so where they say how far a
run got. Its tokens count with the stopped run's, each once. When the continuation fails, gives no text, cannot
start (no saved command line or temporary folder) or does not end in its 10
minutes (the error then says so too), the run ends as below, with the report it had when it was stopped. A
cancel cancels it; it is never continued a second time, whichever ceiling it reached (a run that meets both is
continued once, for the time ceiling), queued again or a cause for a provider's rest. A run cancelled or stopped
otherwise is not continued.

A Claude Code run stopped at a ceiling with no report has its notes along the way as its report. At the
time ceiling, a line follows them: the last tool call the session record shows the worker starting, whether
or not it ended, and how many minutes before the stop it started (a Bash call's command on one line, cut
to 300 characters; another tool's name and its file path or pattern). Many minutes there points to one
long command. The line appears when the session record holds a tool call.

Codex and Antigravity runs end at either ceiling. At a ceiling or on cancellation, the adapters keep the
messages written so far and add a short list of recent tool steps when available. At the run's end, hansa
keeps the adapter's stdout answer (`run.json`) with its subtype, counted turns and the usage the provider
reported, and uses its text as the report. Codex's usage comes from its latest `turn.completed` event. Before
any message, tool step or usage, a stop signal leaves no answer. See [Codex](codex.md#stopping-runs) and
[Antigravity](antigravity.md#how-it-runs).

The launch instructions ask workers and verifiers on both adapters to write down findings as they go and
report before either limit. The failed task and its post say whether anything was kept and point to
`hansa show ID --report` when there is a report. Split the task or, if it was simply long, raise the limit
it reached.

One Bash call of a task or verification worker may run as long as the lane's
check may, plus 5 minutes, but never past the worker's own limit: hansa sets
Claude Code's `BASH_MAX_TIMEOUT_MS` to that (without it a call may run at most
10 minutes). The check's limit is the lane's `merge_timeout_min`, else its
`timeout_min`; the worker's is `timeout_min`. A call that asks for no timeout
still stops after 10 minutes (`BASH_DEFAULT_TIMEOUT_MS`; less when the most is
less), so a command that hangs does not hold it for the whole limit. Workers
are told these limits in minutes, to give the Bash tool's timeout (in
milliseconds, up to the most) for a long build or suite, and to run it in the
foreground, in one Bash call, never in the background while they end their
turn.

A failed write in `hansa serve` does not keep it from stopping runs at their time limit: see
[Free space](desk.md#free-space).

The worker rereads each request and reports omissions, partial work, departures and steps
skipped out of caution first, with reasons, or says there were none. It then says what it
changed and how it checked it. If the task gets the code wrong, contradicts itself or would
lose data or break working behaviour, the worker leaves that part alone, does the independent
work and gives the finding and proposal on one `Question:` line near the top. For a small
doubt it chooses the reading that serves the task and reports that choice.

A worker's report ends with `Changelog: SENTENCE` for users, or `Changelog: none`.
Follow-ups describe the whole change on their branch. Verifications need no changelog line.

The report is the worker's last message before a notice from its
own background work (a watch it started timing out, say) opened another turn
after it had stopped. Text it wrote answering such a notice follows the
report, under a line saying it was written after, when a background notice
came in. A worker that does end its turn while
background work it started still runs is resumed once, in the same session,
with a short message: that work was stopped with it, so it runs it again in the
foreground, waits for it, then reports; the report kept is the one it writes
after the resume. Only once for background work: a second time it ends as it
is, and `hansa show` says what was still running (a resumed run that then reaches a ceiling is
continued once more, for its report, as above). The time limit counts from the task's
start, across both runs. When the task is queued again for a new try (after a
dropped connection, say), that try starts with nothing of the earlier try's
resume: it may be resumed once in its own right, and the earlier try's turns
and tokens stay on the task's record of its tries.

When hansa stops leftover processes, `hansa show ID` lists their commands. A
command over 120 characters keeps its beginning and end, with ` ... ` between,
so a long interpreter path does not hide a script's name at the end.

## Dropped connections and usage limits

After a dropped connection, a usage limit or a lost login, hansa carries on new commits without keys or
markers, unless the run began with update conflicts. Otherwise it keeps earlier carried work, or repeats the
original start and update. `hansa show` says where and why. The next try goes on in the cut-off try's
conversation where it can ([A try hansa starts again by itself](#a-try-hansa-starts-again-by-itself)).
Each attempt keeps its actual starting commit, including a final failed attempt.
Show labels that final attempt `last try` (or `last run`); earlier attempts keep
their own starts, including commits carried from another run.
Time in the queue while a provider is unreachable or resting does not use the run's time ceiling.

A worker result can start a rest or mark the provider unreachable only if its settings and key still match
what the worker launched with. This includes a key from the entry named by `connection`. hansa records the
task's outcome even when the provider has changed.

A worker or verification the system killed (SIGKILL: exit -9, or 137 through a wrapper) after the lane's
setup, before it wrote its result, is queued again once the same way, without using a try, whatever its
stderr says of the provider. `hansa status` gives the kill as its last run while it waits; what the killed run
reported, if anything, is not kept: the next run's report replaces it. A second kill in the task fails it: the
machine may be short of memory, so fewer runs at once may help (`hansa concurrency`).
On Linux, the run's record, `hansa show` and its end notice give any rise in the kernel's `oom_kill`
count while it ran, including both runs' known counts after two kills. This counts processes killed on the
whole machine, not just this task; a missing or unreadable count changes nothing. A setup is covered by the
run it belongs to.

### Retries after a dropped connection

A run that ends on a dropped connection queues again and its provider becomes unreachable: nothing
else starts on it until it answers a check. `hansa serve` sends the same one-line request as
`hansa ping` every 3 minutes, with a 90-second timeout, without holding up other lanes.
The outage's start, reason and check times stay with the provider's state across server restarts.
`hansa status` and the page give those details, the last check's result and how many tasks wait for it.
When a check answers, those tasks carry on from their last commits as above, on the same provider.

A drop while the provider is already marked unreachable uses no try and does not count toward a
task's two drops. A second counted drop, after the provider answered a check in between, fails the
task with "the connection to the provider failed twice, so hansa stopped trying". Verifications follow
the same rule. This prevents one continuing outage from failing tasks; if the provider answers checks
but its long runs keep dropping, the task still fails after two drops. A report written before the
connection went ends as before. Usage limits, key or login problems and system kills keep their own rules.

hansa reads only Claude Code's own error lines for a dropped connection: one that begins `API Error`
(a 5xx, a connection error or reset, a request that timed out, an overloaded
provider, unable to connect, but not a certificate error), one that begins
with a connection reset, refused or closed, a socket hang up, a fetch that failed or "Connection lost while your
computer was asleep", one that ends `(ENETUNREACH)`, and the API's
`overloaded_error`. A test that
timed out, or a log line saying "overloaded", is the task's own failure.

### When a provider hits a usage limit

When a provider answers with a usage limit (HTTP 429, or the wording of one), it rests: no task
starts on it until the rest ends, and a task stopped by the limit moves to the next ready provider of its
lane, or waits for one.

- **Until the reset time, when the error gives one**, and a minute, for at most 31 days. hansa reads a
  clock time (`You've hit your session limit · resets 3pm (Europe/Berlin)`, as Claude Code prints a
  subscription's limit), a date and time (`resets Oct 9, 3pm (Europe/Berlin)`, `resets 2026-08-08 00:00
  UTC`), a Unix time (`usage limit reached|1760000000`, `resets_at`), a `retry-after` value given in the
  message, and "in N minutes" or "in N hours" (`Please try again in 20 minutes`). A time without a zone is
  the machine's local time; a month and day without a year is in the year that puts it nearest to now.
  A time up to an hour past gives about a minute's rest, and a clock time further past means tomorrow's;
  a form hansa is unsure of, a dated time more than an hour past, or a line it cannot read gets the length below.
- **Else for the desk's `cool_minutes`**, 30 by default.
- **Check long usage rests while work waits.** `hansa serve` sends the same small request as
  `hansa ping` every `cool_minutes`, starting one interval after the limit, when a queued task needs
  that provider and has no ready alternative. This finds limits lifted early by the account's owner.
  It checks only usage rests with a recorded reset time and more than one interval left; fixed rests,
  credit, key and login rests are not checked. Pausing the desk or falling below its disk or memory
  floor prevents checks. A failed automatic check records its answer but leaves the rest unchanged,
  and posts nothing to the coordinator (a failed `hansa ping` or page check that begins a rest does).
  A good check ends the rest, including shared rests as below. If real work hits the limit again after
  that check, hansa stops automatic checks for the new rest: wait for its end, ping, or check on the
  page. This guard prevents a tiny successful request from repeatedly restarting work that cannot run;
  a real answer consumes the guard. `status` and `explain provider NAME` say the interval or why
  automatic checks are off. Checks run one at a time per provider, without holding up dispatch.
- **No lost tries.** A task whose run ended on its provider's usage limit goes back to the queue without
  using one of its 3 tries, 5 times; after that, each such end counts as a try, so a provider that hits its
  limit again right after each rest cannot hold a task forever. Any other failure counts as before.
  `hansa show ID` says until when the task waits; `hansa status` and `hansa explain provider P` say until
  when each provider rests and why (the reset time it read, or its fixed length), and its rest length.
- **Other desks on the same account learn the rest too.** Desks sharing a subscription's Claude Code
  folder, a Codex provider's Codex home (`codex_home`, with links and case-insensitive spellings resolved),
  an Antigravity provider's home (`antigravity_home`, the same way),
  or a key provider's exact endpoint and key, hold new runs until the same time. Codex and Antigravity rests
  never share with other provider kinds. `show` and `status` say when another desk found the limit. Different folders
  or keys do not share rests; expired rests are ignored. Providers on one desk sharing that login also
  share usage rests, and rest together when the connection itself is the problem (below).
  A good `hansa ping NAME` or page check ends a shared usage rest when the checked provider has the
  same configured model as the one that found the limit. Other desks become ready on their next
  provider read, including the desk that recorded the limit. A good check of a different model frees
  only that provider until a new usage limit is recorded; the original model may still be limited.
  Older records without a model count as the same model. A failed check does not clear a rest.
  The account's `provider-rests.json`, beside `desks.json` in
  `$XDG_STATE_HOME/hansa` (default `~/.local/state/hansa`), holds SHA-256 login, source-desk,
  source-provider and configured-model hashes, usage-rest start/end, reset and clearing times,
  automatic-check success times and the repeated-limit guard, and credit
  rest/top-up times, with no key, endpoint, path, model name or error text in clear.
  Workers, setups and checks cannot read that folder. If the file is missing, unreadable or damaged,
  each desk uses its own rests as before.
- **Every try costs, and counts.** When a task goes back to the queue for another try (after a usage limit or a
  dropped connection, for example), that run's tokens, turns and worth are kept on the
  task's record of its tries; a run an earlier `hansa serve` started and lost track of is read from its session record
  as the task goes back. A run hansa resumed counts with the run before it, the resumed part read from
  the session record after the resume only (when those rows carry no counts, from its answer, less the run
  before it: a resumed answer's totals cover the whole conversation). A run continued after the time ceiling
  counts the same way. `hansa cost` (also `--by task`, which shows each task's runs
  and turns), `hansa show`, and the page's cost and task view count every try once, by when each run ended.

Credit errors (`credit balance is too low`, HTTP/API Error 402, `insufficient balance`,
`insufficient_balance`, `insufficient_quota`, `余额不足`) rest indefinitely, surviving server restarts.
A plan that cannot use the provider (a Codex provider's `upgrade to Plus`), or an Antigravity provider's spend
cap or prepaid balance reached, rests the same way. Hansa quotes
a short excerpt of the provider's message on one line and asks the principal to confirm on the page once
the plan is upgraded.
Only the principal ends this rest: press **Topped up** on that provider's row in **Settings, Providers**,
or save a new key. The coordinator cannot end it, even with `hansa ping`.
A **Topped up** confirmation clears that login's credit rest on every desk on the account.
Saving a different key lets this desk use that key; it leaves the old login's shared rest in place.
The task moves to the lane's next provider without using a try; if all rest, it waits.

**One connection, one rest.** Provider entries of a desk on the same connection (the same login as for shared
usage rests above: a subscription's Claude Code folder, a Codex or Antigravity home, or an endpoint and key, whether an entry
names another under `connection` or was written with the same values) rest together when the connection itself
is the problem:

| what happened to one entry | its desk's other entries on the same connection | other desks on the account |
|---|---|---|
| usage limit | rest until the same time, as before | rest until the same time, as before |
| out of credit (or a plan to upgrade) | rest at once, for the same reason; one credit alert names them all; a **Topped up** on any of them, or a new key saved for the entry whose key they use, brings them back | rest too, as before; a **Topped up** on any desk ends it for all |
| lost login, or key rejected | rest too; a good `hansa ping` or page check of any of them, or a new key saved for the entry whose key they use, brings them back; the coordinator is told once, in one line naming them | not shared |
| the provider does not know this entry's model | do not rest | not shared |
| endpoint unreachable | do not rest | not shared |

A task waiting for one of them moves to the lane's next ready provider without using a try, as for any rest.
An entry written the old way with its own copy of the key keeps resting after a new key is saved for another
entry: its key is still the old one. An entry added while the others already rest for credit does not take
that rest; it rests on its own first such error.
Once per credit rest, hansa posts a line to the coordinator and runs the principal's alert command,
if set, and sends to enabled push addresses. `status`, `show`, `explain provider P`, and the provider's page row
say why and since when.

If a provider does not know its configured model (`model_not_found`, or equivalent model wording with
HTTP 400 or 404), the task returns to the queue for the lane's next ready provider without using a try.
Compatible, subscription, Codex and Antigravity providers, including the legacy Codex adapter, rest without a deadline. A passing
`hansa ping NAME` or page **Check**, or the principal changing that provider's model in settings, ends this rest.
For a compatible provider, saving its key on the page (**Settings, Providers**) also ends it; a subscription
provider's card there has a login folder and no key, so change its model or press **Check**.
Failed checks and time do not end it; hansa does not
check it automatically. Status, explain, waiting reasons and the provider's row name the model and remedy.
Once per rest, hansa posts the reason to the coordinator through the same event inbox as a credit rest;
it also sends the principal an urgent `model` alert through the alert command or enabled push addresses,
naming the provider and model and asking them to change its model in settings for a Codex or Antigravity provider, its model
on the page (**Settings, Providers**) for a subscription provider (it has a login, not a key), or its model or key
there for a compatible endpoint.
Like a credit alert, the queued notice still sends if the rest ends before delivery. Only the desk recording
the rest alerts; unknown-model rests stay local rather than sharing across desks on the account, or with other
entries on the same connection: each entry has its own model.
A task's own `--model` choice, when used by a subscription provider, fails
immediately with the model reason, without using a try or resting the provider. Other HTTP 400 errors
keep their usual behavior. This hold prevents every queued task failing on the same configuration;
keep it while provider model choices can be rejected at runtime.

A lost login is not the task's doing either. When a run says it is not logged in (`Please run /login`), or a
subscription provider's run ends with HTTP 401 because its login ran out (`OAuth token has expired`), the
provider rests for a day, until a `hansa ping` of it answers, and the task moves to the lane's next provider
without using a try. A subscription provider's line says to log in with `claude` (with its `CLAUDE_CONFIG_DIR`
when it has one) and then `hansa ping NAME`. A Codex provider's run that is not logged in, or ends with HTTP 401
or 403, rests the provider until it is logged in again and `hansa ping NAME` answers; its line gives Codex's own
login command with the provider's home. An [Antigravity](antigravity.md) provider's run rests the same way, and
its line gives `agy`'s sign-in command with the provider's home. A key a compatible provider's endpoint rejects (HTTP 401 or 403)
still uses a try, and saving a new key brings that provider back.

A successful `hansa ping NAME` keeps its `NAME: ok - MODEL` line and also says when it ended the rest
after a usage limit, lost login or unknown model, so tasks waiting for that provider can start again.
If a credit rest still holds, the ping says it stays until the principal confirms a top-up on the page
or saves a new key.

`hansa show` says “no try used” for runs that used none of the task's tries, including a lost login
or a dropped connection during an already recorded outage. The provider's saved rest kind supplies
the login or key remedy on the page, even when the provider reports different wording.

After `hansa lane set L providers ...`, queued tasks, including those waiting for a resting provider,
use the first ready provider in the new order. If none is ready, they wait.
A dropped-connection retry keeps its provider if still listed. Running work keeps its provider.
`lane set` and `lane add --providers` accept comma-separated names with spaces around them
(quote `"claude, spare"` in the shell). Each provider must appear only once, to avoid repeating a
fallback entry; a duplicate is refused by name before anything changes. Existing saved lists with
duplicates still load and run.

`hansa retry` uses its destination lane's current provider order.

Verification on L uses L's current order;
on a verify lane, that lane's order. Neither inherits the parent's provider; readiness decides which runs.

### When a provider's safety check stops a run

The task or verification ends `blocked`. hansa tries nothing else and changes neither model nor provider.
It sets the run's output aside in `.hansa/blocked/<id>/` and opens a to-do for the principal.
hansa keeps the safety decision through a full disk. Once writes succeed, `hansa serve` finishes the block
and opens the to-do once. As soon as the provider records the stop, the CLI and page hide the run's
progress and output. At the start of the block, hansa removes commands and descriptions from the task's
earlier process-stop and resume events. If it still needs to rewrite the log or write its fixed `result.md`,
`blocked.note` says which write is pending. Later rounds retry those writes, including after a server restart.
While hansa finishes the block, cancel is refused and closing or retrying a parent leaves its verification
for the principal. The lane stays occupied until cleanup finishes. If the blocked run has a worktree and
a starting commit, Git cleanup deletes the repository's cached `info/refs` even if worktree preparation
or cleanup fails. Deletion requires finding the common Git folder. hansa records a problem if it cannot
find the folder or delete the file. After the worktree steps, hansa tries to remove the reflog of each
notes ref it rewrote to keep notes on other commits.
Once a verification has ended `blocked`,
closing, retrying or merging its parent records a `closed` note on the verification. Its entry leaves
`hansa status` once the principal's to-do is also closed.
hansa tells the coordinator that the run stopped and a to-do is open, keeping the output out of their session.
The coordinator tells the principal in the conversation what happened and what the task was for.
The principal tells the coordinator what to do with the task (try it again, give it to another lane, drop it, or wait).
The task waits until the coordinator closes the to-do with the principal's words (`hansa ask --close N "<outcome>"`).
The coordinator then follows that decision. `hansa retry` starts from the base in a new conversation.

hansa acts only on how the run ends. Setting its output aside guards against reading it by accident.

## A check's output

`hansa show ID` gives a failed check's failing tests and its last lines. `hansa show ID --check` gives the task's
last check and its last merge check apart, each under a line of its own (`== check ...`, `== merge check ...`):
how it ended, the file in the task's folder with its saved output (`check.log`, `merge-check.log`, or
`merge-setup.log` when the lane's setup failed before the merge check) with line and byte counts, and up to its
last 20 lines, indented and with terminal escape sequences stripped.
`hansa lane try L` shows up to 15 lines per step, each capped at 200 characters.
Carriage returns split progress updates into lines. The preview strips terminal
sequences and shows remaining control characters as visible escapes.
The terminal report in `hansa show ID` keeps line breaks and tabs and shows
other control characters as visible escapes so they cannot affect the display.
hansa saves the full report from the worker's answer, with keys removed. `hansa show ID` previews
up to 400 lines and 40,000 characters of report text. Use `hansa show ID --report`
for the whole saved report or `hansa show ID --full` for the full task view.
`hansa show ID --check-log` and `hansa show ID --merge-check-log` print the saved output with keys removed.
For large logs, hansa keeps about 2 MiB from each end and adds a line saying how many bytes it left out.
For setups and checks, a command killed by a signal exits with 128 plus the signal number on both Linux
and macOS. On Linux, a failed check or merge check runs once more only when hansa could read `oom_kill`
at both ends and its count rose, and hansa did not stop the run itself. Any failing exit, or no exit code,
can qualify; exit 137 or a missing exit alone cannot. Without a readable, rising count it ends as before.
A passing check keeps its count and passes. Cancellation, time ceilings and other stops made by hansa
never cause this retry. A merge check whose lane setup fails is not run again and shows the setup's
output as before. The rerun gets the lane's full time ceiling; a merge check keeps its place in line and
merges if it passes.
`hansa show ID --check` gives the first run's exit, last lines and the machine-wide evidence. The first run's
note records only what happened; hansa says it ran again only after the rerun starts. The first
run stays recorded if the base then moves and another merge check runs. If the rerun fails while the count
rises again, it says "failed twice while the out-of-memory killer ran" with both counts and a memory hint
(`hansa concurrency`); a rerun that fails without a rising count ends as an ordinary failed check.
Lane tries are requested by hand and
releases never restart: both only keep the count.

## Effort

Effort tells the model how much reasoning to spend on a run. The values are `low`, `medium`,
`high`, `xhigh` and `max`; a provider may not support every value.

Each run is started with an effort, and hansa records where it came from: a task's own `--effort` (`hansa add`,
`hansa retry`, `hansa verify`), else its provider's default effort (set on the page), else none, which leaves
it to claude's own default. Lanes have no effort setting. `hansa show ID` gives
it beside the provider and model (`claude (opus, effort high from the task's --effort)`), `hansa status`
gives it for each running task (and `hansa status --json` as `effort` and `effort_from`), and an earlier try
started with another model or effort names its own. On a provider whose endpoint is not Claude's own (kind
`compatible`: any endpoint that speaks the Anthropic API) they add that the endpoint may ignore effort: hansa
passes it on, but some such endpoints do not act on it.

The [optional Codex adapter](../contrib/codex/README.md) runs a provider of the kind `codex` and passes the
effort on to Codex (`model_reasoning_effort`); with none, it uses `high`. On a desk set up the old way, it also
reads `HANSA_CODEX_EFFORT` from `codex.env`, and `--effort` takes precedence. At startup it refuses an invalid effort, an unknown `HANSA_CODEX_` key in `codex.env`, or a setting whose value
still holds an example's `(default: ...)` note, before starting Codex. These checks guard against configuration
typos while the adapter reads user-edited env files (never for a provider of the kind `codex`, whose settings
the page checks). Unknown-key errors name the file, key and supported keys;
missing-setting errors name the file too (`trial.env` when the older filename was read). Assignments may start
with `export`; comments, blank lines and unrelated keys are ignored. Environment settings still override the
file. Keep these checks while this file format is supported; they can go when validated configuration replaces it.

The [Antigravity adapter](antigravity.md) passes the effort on to `agy` (`--effort`), except for a model id that
already ends in its level (`gemini-4-neon-high`): there the name decides.

## Queuing after another task

`hansa add` refuses a lane absent from settings and lists the desk's lanes, so a typo cannot leave a task
waiting indefinitely. Its queued reply includes the wait reason when the task cannot start now, including a
paused desk or a disk or memory floor. If `hansa serve` is down, it gives the command to start that desk and
does not promise a session post.

`hansa add "<task>" --after T` queues work now and starts it only when T has been merged into
the new task's lane's base branch. Repeat `--after T` for several prerequisites; every one must
be merged. A prerequisite already merged adds no wait. While waiting, the task takes no lane
or concurrency slot, and unrelated queued work can start. `hansa status`, `hansa show ID` and
the page name only the prerequisites still outstanding. For these tasks, `hansa show ID` uses
the same waiting or held reason as `hansa status` in its `meaning:` line.
`hansa help queuing` gives these rules.

Each T must already exist and have a lane on the same repository and base branch as the new
task's lane. Without `--lane`, hansa may choose any work lane on the prerequisites' repository
and base. An unassigned prerequisite is accepted when its eligible lanes all have the same
repository and base (or an earlier `--after` already fixed its target). A missing task, a
verification, an ambiguous target, or a different repository or base is refused before anything
is queued. This check prevents starting work without the changes it needs; it remains necessary
while `--after` accepts task references. The target is saved with the task, so changing a lane
cannot silently send it to another repository or base.

When T is sent back with `hansa retry`, the task waits for its latest follow-up, through any
number of retries. Once a task in that chain is merged, the dependency is met: a later follow-up of
merged work adds no wait and holds nothing, whether it waits, is cancelled or is closed.
If the latest task is closed, cancelled or fails without being sent back, the
dependent task stays queued but held. Hansa posts the reason to its coordinator once for that
dependency and attempt, naming both tasks and the choices: `hansa cancel ID` to drop the waiting
task, or `hansa retry T` (the latest follow-up when there is one). A later retry and merge clears
the hold automatically. Dependencies and notice records survive a server restart. Cancelling
the waiting task works as for any queued task; a retry of it keeps its dependencies.
`hansa close T` also names the queued tasks waiting for T, including through earlier
rounds, and says they stay queued and held, with the commands to cancel them or retry T.

## Task text and options

Give text inline or with `--file PATH`. `--file` accepts up to 1 MiB and `--file -` reads from standard
input, including pipes and here-documents. A named source must still be the same regular file when
opened. Text files, including regular files redirected to standard input, follow the same worker read
permissions as new attachments, following symbolic links and checking private hard links. The check
applies to `add`, `retry` and `lane brief`, including before handing text to the desk's account. A refusal
changes nothing.

Give words or a file, not both: hansa refuses the combination so words cannot silently be dropped.
`hansa add` refuses empty or whitespace-only task text and a `--max-turns` below 1; omit that option
to use the lane's limit. These checks keep empty work and invalid turn limits out of the queue.
An empty or whitespace-only `--title` uses the task text's first line, cut at 80 characters.
An explicit title must be on one line and at most 200 characters, since it goes into commit messages
and task lists. These input rules remain while tasks and titles serve those purposes.

`--model` applies only to Claude subscription providers; other providers use their own model.
`hansa lane` lists the lanes; `hansa explain lane NAME` shows a lane's provider order.

Add screenshots, patches or logs with repeatable `--attach PATH`. Copies are saved under `.hansa/`
when queued, so later source edits change nothing. Retry inherits them
and accepts more with `--attach`; verification inherits them too. Each run gets copies under its
temporary `attach/`, named in its instructions by full path. `hansa show ID` lists names and sizes.
An attachment source must still be the same regular file when opened. To keep private data closed,
hansa refuses sources workers may not read (following links) and files holding provider keys.
Limits: 20 files, 20 MB total, distinct names, including inherited files.

## Pictures a run keeps

Every worker and verifier run gets a folder for pictures to show the principal, named to its
commands in `HANSA_PICTURES_DIR` (for Claude Code workers and for workers using the Codex or Antigravity adapter).
It is in the run's temporary folder, in the per-user folder that is its commands' `TMPDIR`. When the
run ends, however it ends (done, failed, stopped at a ceiling, cancelled), hansa takes what passes out
of it before the temporary folder is removed, and keeps it in the task's folder,
`tasks/<id>/pictures/`, where the coordinator can read it and workers cannot.

Leave pictures when a change alters what someone sees. Name each for what it shows and cover
desktop and phone widths and each language where they apply. Verifiers take their own pictures
of what they saw. Keep keys, tokens, passwords and people's private data out of every picture.

| What lies in the folder | What hansa does |
|---|---|
| A regular file whose bytes begin as PNG, JPEG or WebP, at most 2 MiB (2,097,152 bytes), named `.png`, `.jpg`, `.jpeg` or `.webp` (any case) | kept under its own name made safe: letters, digits, `-`, `_` and `.` only (others become `-`), at most 80 characters, the extension lower-cased; two that come out the same get `-2`, `-3` |
| The same, with bytes of another of the three kinds than its extension says | kept under the extension its bytes say |
| Anything else (SVG, HTML, a script, text, PDF), whatever its name | left out: not a picture |
| A file over 2 MiB | left out: too large |
| More than 8 that pass in one run | the first 8 by name kept; the rest left out: more than 8 |
| More than 1,000 names in the folder | only the first 1,000 by name are looked at; the rest are left out unread |
| A link, a hard link to a file elsewhere (more links than names in the folder), a FIFO, a device or a folder | never followed or read; left out: not a plain file |
| A file that changes or vanishes while hansa reads it | left out: changed while hansa read it |
| A picture whose bytes hold a key the desk knows, or that hansa cannot check against the desk's keys | left out: holds a key |
| Nothing, or no folder, or something else in its place | nothing kept, nothing said |

The task's record lists what was kept (`pictures`: name, bytes, kind, run) and what was left out and why.
`hansa show ID` prints the list with the folder's path, the "left out" lines (so the coordinator can tell the
worker next time), and for a task that was verified the verifications' pictures too. A follow-up
(`hansa retry`) keeps its own list; its `hansa show` gives the earlier task's only as
`earlier: tNNN has N`. When the desk's volume is under its [floor of free space](desk.md#free-space), or
the copy fails, nothing of that run is kept and `hansa show` says so in one line. A run's outcome, its commit,
its check and its verdict never depend on its pictures.

On the page, open the task to see **Pictures** under its report and **What the verifier saw**
at its verification step, if those runs left pictures. Open a picture for a larger view. One larger than the
screen opens fitted to it; tap or click the picture to see it at its real size, scrolling both ways, and again to
fit it. From a list of more than one, Previous and Next, the left and right arrow keys and a sideways swipe
move through that list, with a count and the name ("2 / 8 · shot.png"); Previous on the first and Next on the
last are disabled (the focus then moves to the other button, so the arrow keys go on working wherever the
focus is), a swipe at real size scrolls the picture instead, and the next picture is shown fitted. One
that cannot be loaded says so, and the others are still a press away. The view keeps one size and its controls
keep their places from picture to picture, whatever the picture's shape or the length of its name: the count
has a box of its own, a long name is cut with "…" and shown whole when the pointer rests on it. Close, Escape
or a click outside the picture closes the view only, and the focus goes back to the small picture of the one
last shown; a click on the hint line or in the controls' row that hits no button does nothing. At phone
width the view's buttons and the picture counts are at least 44 px tall to press.

The folder was the worker's, so hansa treats every name and byte in it as hostile: it opens the folder and each
file without following a link, reads a file only once it has checked that what it opened is the regular file it
looked at, reads at most 2 MiB and one byte, starts no program, and copies the bytes as they are, never decoding
or re-encoding them. The key check looks for known keys as text in the file's bytes. Hansa cannot read a key drawn
in a picture or stored in a compressed part of the file. Kept pictures stay with the task.

## Writing a task a verification can judge

A verification judges a change against the task's text, so most rounds of sending work back start in
that text. What holds up:

- Ask for the use that is needed. For a rare case (a lane removed and made again elsewhere, a cancel
  between two steps, records from an older hansa), say what the change does with it: refuse it with a
  way out ("give the work again with `hansa add`"), or accept it as it is. Do not ask for it to be
  handled.
- Give the cases of ordinary use as a table up front, one row each, with what each should do. A rare
  case gets a row only to say "refused" or "accepted as it is".
- Avoid "never", "any" and "all" in what you ask: each is a promise about every state.
- Ask for behaviour built on facts hansa or the program has (an exit code, a count it read), not on
  guesses about what another program did.
- When you ask for a test, say which failure a user would meet that it catches. Tests of test helpers
  or fixtures are not needed.
- When a task changes behaviour that existing tests pin, say which tests may change with it, or allow
  assertions of the old behaviour to change. Ask the worker to report each test it changed. Saying
  "keep every existing test" alone leaves it to fail its check or bend the change around an old test.
- In what a change stores or shows, ask for what happened, not a forecast: something coming in
  between makes a forecast wrong.
- Write the verification's text from the task's: the same rows, nothing stricter, and the list of
  what is accepted as it is.
- Send work back to narrow it. Removing a condition can widen what a change does; widening is a new
  task.
- Check the technical facts a task states on the machine, with the version the desk runs, before you
  queue it: an option's spelling, what a version does, where a file is.
- Check the names a task quotes from the code on the base branch as it is now. Give a line number
  only beside the name, as a guide.
- Put what workers cannot read into the task in full. A worker does not stop when a file the task
  names is closed to it: it works from what the task says.
- A task that changes how something starts, or the environment it starts in, lists each way the real
  desk starts that thing, and asks for a test that goes through one of those ways (its wrapper, its
  temporary folder), not only a call of the function.
- The numbers in a report are the ones this run produced, not copied from earlier text; workers are
  told so.

### Which provider for which task

Advice, not a rule hansa enforces:

- A task about a tool's own behaviour (its options, settings, hooks, plugins) goes to a model made for
  that tool or that knows it, and the task pastes in the parts of the tool's documentation it needs.
- With a provider that tends to write long, give long text tasks a word limit.

## Merging, the merge check and conflicts

File names read from git are kept as written, including non-ASCII characters, spaces, quotes and
backslashes, regardless of the repository's or account's `core.quotePath` setting. This applies to
new task file records, release file matching, conflict reports and the files given to an `--update`
worker. `hansa show` uses the recorded names; `hansa diff --stat` and `hansa git` show non-ASCII
names as written. Names already saved by an older hansa are left as saved.

`hansa diff ID [path ...] [--stat]` shows the recorded task's changes against its base.
Paths are relative to the repository, without `..`. If the task's lane or worktree was removed,
hansa says so and reads the recorded change from a remaining lane's repository when its task
branch still holds that commit. Otherwise it names the branch and its recorded repository.

For a follow-up, `hansa diff NEW --new` shows only what it added to the earlier task.
With `retry --update`, changes brought in from the base are left out. A clean merge is skipped;
an update with no merge is treated like a plain follow-up. For a conflicted merge, the output
shows its resolution against git's recreated conflict markers, then changes committed after
the merge. Path filters and `--stat` apply to both parts; their statistics are separate and the
resolution counts removal of the markers. This uses git's `--remerge-diff` (git 2.36 or newer).
If git cannot read the change, hansa gives its reason instead of a traceback.

`hansa verify ID` chooses a verify lane listing the task's lane: free first, then fewest queued,
then lanes' order; otherwise its own lane. `--lane L` overrides this. Verifying the same task again
goes on in the earlier verification's conversation where it can; verify on another lane for other
eyes ([A repeated verification](#a-repeated-verification)).

`hansa add` and `hansa retry` accept `--verify` to queue this verification after a passing check
(or with no check), if the task ends done with changes. `--verify-lane L`, `--verify-effort E`
and `--verify-note "text"` give its lane, effort and note; each implies `--verify`.
If the worker asks a question, automatic verification waits and hansa posts the task.
Read `hansa show ID` and answer with `hansa retry ID "<answer>"` using the verification
options in the post. A retry inherits no verification options on its own.

When verification runs, the verdict goes to the task's session without posting the task first.
If queueing is refused, the task stays done and is posted with the reason, so you can run
`hansa verify` yourself. Hansa never merges by itself.
When these options lead to a verification, the review alert starts when the verification ends by
itself. After a verification is cancelled, no review alert fires; the task shows in `hansa status`.
A verification queued by hand leaves the review alert unchanged for tasks queued without these options.

Before running anything, the verifier lists requests from the task and, for a follow-up,
this round's note. It checks each against the change for full, partial, missing or different work.
It then flags omissions and false claims in the worker's report and judges by what it sees when it runs the change.

Just before the verdict, the verifier writes `Not looked at:` followed by a line or short list in
plain words. It names what someone might assume the verifier saw or tried, such as a phone width,
a language, a browser, a state or opening the page from outside. If there is nothing to list, the
line reads `Not looked at: nothing I know of`. Put the line after a blank line. Give a bulleted list
its own heading at the same level as any `Notes` heading.

A verification ends with `VERDICT: holds`, `VERDICT: holds, with notes`,
`VERDICT: does not hold` or `VERDICT: unsure`. hansa reads only the answer's final line, leaving out
fenced code blocks and the Codex adapter's warning lines: the line may be bold or in code, but not quoted
or listed, and text after it means no verdict. Another verdict line in that answer that names a different
verdict makes it `unsure`. After a background notice, the report and each later part are read alone, and the
last part with a verdict gives it.
Its completion post suggests `hansa merge ID` for "holds". For "holds, with notes",
it first points to `hansa show VID --report` for the notes, then to the merge.
For "does not hold" or "unsure", read that report, then retry the task or merge.
The merge suggestion uses `--despite-check` only for "does not hold"; "unsure"
offers plain `hansa merge ID`. The suggested retry explicitly includes `--verify` and
keeps the verification request's lane and effort options when given; a bare
`hansa retry` still inherits no verification request. A finished verification's
next step does not offer `hansa close VID`: merging its task closes it too.
When an open principal to-do holds the task's merge, the next step in
`hansa show ID` and the completion post say to record the principal's answer
with `hansa ask --close N "<outcome>"`.

It says "does not hold" when ordinary use misses something the task asked for
or breaks something that worked before; in any state, when the change merges
into the wrong branch, loses work, shows a key, or reports a check passed that
did not pass; or when the only tests for a named defect still pass with the
code undone. Reporting an omission does not excuse it unless the task or a later note allows
it, and a note withdrawing one demand leaves the others in force. If the task misstates the
code, makes incompatible demands or would lose data or break what works, the verifier explains
the fault at the top of its report. It excuses only what the worker left out because of that
fault, judges the rest and ends with `VERDICT: unsure` if nothing else counts against the change.

"Holds, with notes" means everything holds in ordinary use and the gaps found
show only in rare combinations of states: something coming between two steps
(a cancel, a restart, a failed write), old records or settings, or a setting
made by hand. The failures above still mean "does not hold". The report lists
the gaps under "Notes", each with what it would take to meet it. This verdict
counts as "holds" for merging, including release files, and for the suggested
next step. Show, the page and the merge command name the verification with
the notes. Only "does not hold" counts toward the advice to rethink below.

New verifications keep each top-level list item under the last Notes heading
(any level), including sub-items, as `VID.N`, with the checked task, title and
time. A plain `Notes:` line (bold `**Notes:**` too) also starts the notes when
no Notes heading follows it: its list ends at the next heading or at the next
non-list line at the left margin, such as `VERDICT: ...`.
After a Notes section starts, a `Not looked at:` line at the left margin
outside a code fence ends it, even when the label is bold. Missing or unlisted
Notes keeps one report pointer. Other verdicts and past verifications add
nothing.

Known gaps also include small defects the coordinator spots directly.
Use `hansa gaps add "what" "why it can wait"` to say what went wrong and
where you saw it, with the reason for the initial `later` mark.
The note gets an ID such as `n1` and keeps who added it, from which session
and when, even if the mark changes.
Neither kind of note can be edited or removed, so mark a mistake `wontfix`
with the reason and add the correction.

A defect that blocks no work, or shows only in a rare case, waits: record it
with why it can wait, and fix such defects together later.
Never put off one that concerns security or keys, loses data, blocks other
work or makes a check fail now and then: queue its fix or tell the principal
at once.
Mark one not worth fixing `wontfix`, with the reason and the limit it leaves;
a wish for something new is no defect, so ask the principal instead of
recording it.
When a batch of work ends, run `hansa gaps`: fix with that batch the waiting
ones next to what it changed, queue a batch of fixes of their own, apart from
other work, when the number marked `later` or the age of the oldest passes
what `notes/PROJECT.md` sets (when it sets none, ask the principal), and
decide any that two batches have passed over (fixed or marked `wontfix`).
Then tell the principal how many were recorded, fixed and marked `wontfix`,
naming each `wontfix`.

`hansa gaps` lists unmarked notes oldest first (160-character
previews). Each unmarked note ends with the commands to mark it.
If any notes are marked `later`, the last line gives their count and the
date the oldest was kept.
`hansa gaps mark ID fixed|later|wontfix "why"` requires a reason.
`hansa gaps mark ID queued T ["why"]` names a work task, with an optional
reason. A verification note needs a task on the same repository and base
branch, while an added note can name any work task on the desk.
Marking again replaces the whole mark and records who marked it and when.

`hansa gaps --all` includes marks and reasons, with `[queued T]` for a fix
in progress. `hansa gaps show ID` prints the whole note and, for a queued
fix, names the task and any latest retry. Status counts only unmarked notes.

Hansa follows retries as `--after` does. When the fix merges, hansa marks
the note fixed and names the task that merged, including when it already
merged before the note was marked. Closing or cancelling the fix without
a retry to carry it on clears the mark so the note shows up again.
A failed fix stays queued while it waits for a retry or a close.
Verification notes and their marks persist in `tasks/VID/meta.json`, added
notes and their marks in `.hansa/gaps.json`. Posts give the count of kept notes.
If settlement was interrupted,
it runs again when `hansa serve` starts or another task merges or closes.

`hansa merge ID` merges a task's branch into its lane's base branch. A failed
check blocks it unless the coordinator says `--despite-check` (recorded), and
so does a verification that does not hold. So does a follow-up (`hansa retry`,
with or without `--fresh` or `--update`) with no verification of its own that
holds when the latest verified earlier round of its change did not hold: the
refusal names that verification and the round it judged, and the ways on are
`hansa verify ID` or `hansa merge ID --despite-check`; `hansa show ID` names
`hansa verify ID` first. When that latest earlier verdict was `unsure`, or an
earlier round held, the merge goes on with a note, as before. That is decided
at `hansa merge`; a merge already waiting its turn is not judged again. That
flag skips the merge check even when the base moved; it never overrides
release files, a key, or an open principal to-do linked with `hansa ask --holds --task ID`.
Each merge command takes one ID. A linked to-do holds every task in the same
retry chain. A hold recorded after queueing returns the task to review before
its check starts. If the check is already running, hansa checks for holds
again before landing. A held landing splits a batch so its remaining members
can be checked and landed separately. The saved note in `hansa show ID` and
`hansa status` says which to-dos held that merge attempt. Once the coordinator
records the principal's answer to each one, the usual next step returns.

A missing to-do record is empty. If hansa cannot read the file, it reports
the path and the merge continues through its usual gates. If it cannot read
a task record while tracing a hold, it reports the file path and follows the
links it can read up to that point.

The last definite verdict (`holds`, `holds, with notes`, or `does not hold`)
stands until a later verification gives another definite verdict. A cancelled
or failed verification, one ending without a verdict, or `unsure` takes nothing
back. This keeps a second opinion that gave no answer from clearing a refusal;
it is needed while verification can end without a definite verdict.
`hansa show` names the standing verification and the newest attempt when they
differ. The page's task list, goal evidence, the count of rounds that did not
hold, and the verification report given to a follow-up use that standing verdict.
A newest verification still queued or running continues to hold the merge.
If an earlier verification of the same task and commit reached the opposite
conclusion, Hansa shows the most recent such verification and its verdict
alongside the standing verdict. Both `holds` and `holds, with notes` count
as agreement that the change holds.

The base must still hold the commit the task started from. If the lane was
repointed on an older desk, or its history rewritten, hansa refuses the merge,
names that starting commit, and counts the commits beside the task's own that
would come with it. `--despite-check` cannot override this: use
`hansa retry ID --fresh "<the change on the current base>"`. This guard prevents
bringing old-base history into another base; it is needed while tasks can
outlive base changes or history rewrites. `hansa lane set L base NEW` refuses
while that lane has running or merging tasks, or finished work waiting for
review: merge or close them first (cancel running work first). Queued tasks that
have not started do not hold a base change.

A [merge lane](desk.md) serves its repository and base's checks with its own worktree, sandbox, env, setup, command and limit; otherwise they use the task's lane as below. With a merge lane, a command of its own means its merge command differs from the task lane's check, which the task already passed. For long merge checks and busy task lanes: `hansa lane add m --like a` (the copy has no release targets: a merge lane releases nothing), its own caches through `write` and `env`, then `hansa lane set m merge_lane true`. One per repository and base, it takes no work (a lane with work queued or running cannot become one) and holds only itself, keeping the task lane free; it keeps the task lane's merge message and identity. It is chosen when the check starts: unmarking or removing it while queued restores the task lane, and a check already running keeps the lane it recorded. With every concurrency slot busy, a merge check takes the next slot before new work when a task ends anywhere, and that task's lane waits about one merge check; raising concurrency by one removes the wait if the machine can run the check beside the lanes' work.

- **When it merges at once.** When the base's tip is already in the task's
  recorded head and the lane has no merge check of its own (below), when the
  task has no commits, or when the lane has neither a check nor a `merge_check`,
  `hansa merge` merges with no check; it still waits its turn behind other
  merges into that repository and base, or while a release runs there. A lane
  without a check has its tasks merged untested: give it one with `hansa lane
  set L check "<command>"`.
- **When the base has moved.** When the base has moved (another task was merged
  meanwhile, say) and the lane has a check or a `merge_check`, the two together were never
  checked, and two changes that each pass can fail together. Then `hansa merge`
  does not merge at once: the task becomes `merging`, and its merge check waits
  for the lane to be free. hansa merges the task onto the base as it is then, in
  the lane's worktree, runs the lane's setup and its merge check there, and
  moves the base to exactly that merge commit if the check passes and no
  principal to-do opened meanwhile holds the merge. The coordinator is
  told when it ends: the task ends `merged`, or back in review with `hansa show
  ID` saying why nothing was merged (the check's last lines, or a conflict). If
  the base moves again while it is checked alone, it is checked once more on the new
  tip; after a second move it stops and says so. `--despite-check` merges at
  once without it (recorded). After an override of a failed merge check,
  `hansa show ID` dates the merge and shows the failed check as history.
- **One at a time, or a batch.** Merges into one repository and base branch keep
  the order they were asked. A check starting with others queued behind it takes
  the next ones too, up to its check lane's `merge_batch` (default 4, including
  itself). Set `hansa lane set L merge_batch N` to 1–10; `none` restores 4 and
  1 checks each task separately. This is the merge lane's setting when one serves
  the base, otherwise the task lane's. It stops before an `alone` task, a merge
  needing no check (`plain`), a failed task's `--recheck`, a different check lane,
  or a conflict. An `alone`
  first task takes none. Each member gets its own merge commit, message and
  identity, on top of the preceding member; setup and check run once on the last.
  After a pass, each member's branch, checkout, keys and forbidden words in what
  its own merge adds are checked before the base moves to the last commit. All
  land together, each recorded with its own commit, or none land.
  Any failed or stopped batch, moved base, landing refusal, or restart that cannot
  finish it returns every still-merging member to its old place marked `alone`.
  It stays alone until merged or sent back to review; members with their own
  landing refusal go back to review saying why. A failed batch is not divided:
  its extra check is followed by individual checks in merge order.
  `hansa status`, `hansa show` and the page name the members and whose check runs;
  each member's show points to that check's output and keeps its companions after
  merging. Events record the members at check start and on each merge;
  `merge_checked` keeps the members and any recheck steps with their exits.
  Merges also wait while a release runs in that repository. A plain merge
  waits its turn and, unless a to-do now holds it, goes in without a check
  if the base has still not moved, or with a check as above if it has.
- **Cancelling.** On a running task, `hansa cancel ID` acknowledges the request;
  `hansa serve` ends the task as `cancelled` within seconds. Until then, show and
  status say `cancel requested`, and show's next step is to wait for it to stop.
  A queued task is cancelled immediately. On a `merging` task, cancel stops its merge check
  and puts the task back in review. For a batch member it stops the shared check;
  only that member goes back to review, and the others keep their old places,
  each checked alone.
- **Closing.** `hansa close ID` closes a finished task without merging, or a finished verification
  while keeping its verdict. `cancel` on finished work refuses and points to `close`.
  It also puts away a failed task or verification, whatever stopped it and even when its lane
  has since been removed: the task becomes `cancelled`, closed without merging as one closed from
  review is, and `hansa show` keeps why it failed; a verification stays `failed` with a closed note,
  and the task it checked is unchanged. Closed, neither is listed under `failed (latest)` in
  `hansa status` (which shows the latest five failed that are not closed, and how many more there
  are; `--json` gives the count of all of them as `failed_count`), nor counted failed by a goal.
  A task queued `--after` it is held as for a prerequisite closed without merging; `hansa retry`
  goes as for any closed task. `cancel` on a failed task refuses and points to `close`.
- **`--recheck`.** Whether or not the base has moved, `hansa merge ID --recheck`
  merges the task onto the base's tip when the lane is free, runs the lane's
  setup and merge check there, and lands exactly that commit if the checks
  pass and no to-do holds the merge.
  If the task's check failed or could not run, its lane's check runs
  there too, before the merge check, using the same worktree, sandbox and env
  (the merge lane's when one serves it). Identical commands run once. A failed
  command stops the sequence and nothing merges. This prevents a different
  merge command from bypassing a failed task check; it is needed while the two
  commands can differ. A failed task's recheck runs separately so each task keeps
  the results of its own repeated check. A passed task check needs only the merge
  check, as before.
  Use it once the machine problem is fixed. `hansa show` and the event log keep
  the commands and each exit; the event log also records who asked. A passing
  recheck has a short header, followed by the result of each step.
  With `--despite-check`, the checks are skipped and the override recorded.
- **A check that stopped.** `hansa show ID` and the coordinator's post say why
  it stopped and give the next step for that reason. A check cut off at the
  lane's time ceiling did not finish: run it again with `hansa merge ID
  --recheck`, raising the lane's limit if it needs more time (`hansa lane set L
  timeout_min N` for a task check; for a merge check, its execution lane's
  `merge_timeout_min` when set, else `timeout_min`). If the change made a test
  hang, send it back with `hansa retry ID "make the check finish: ..."`.
  If setup failed before the worker started, fix it with `hansa lane set L
  setup "<command>"`, then `hansa retry ID`. If the merge lane's setup failed,
  the check did not run: fix that lane's setup, then `hansa merge ID`.
  An owner's uncommitted checkout changes prevent the merge, rather than fail
  the check: the owner commits or puts them aside, then runs `hansa merge ID`.
  A [forbidden-word refusal](releases.md#forbidden-words-before-a-release)
  points to removing the words with a fresh retry, correcting the title or
  lane's merge message or identity, or asking the principal; `--despite-check`
  cannot override the word scan. A conflict points to `hansa retry ID --update
  "<how to settle it>"`, or `--fresh` to redo the work. A task check that ran
  and failed normally offers a worker retry, a diff to review, and `--despite-check`.
  If an open to-do holds the merge, `hansa show ID` and the coordinator's post
  offer `hansa ask --close N "<outcome>"` to record the principal's answer
  in place of `--despite-check`.
- **`merge_check` and `merge_timeout_min`.** A lane's merge check runs its check
  unless the lane has a command of its own for it: `hansa lane set L
  merge_check "<command>"`, for what is too slow to run after every task (the
  whole build, packaging, the slow suites). Its time limit is the lane's
  `merge_timeout_min` (`hansa lane set L merge_timeout_min N`; none takes it
  out), else its `timeout_min`, whichever command it runs. A merge check of its
  own runs exactly where the check would (the lane's worktree and sandbox, after
  its setup, on the merged tree), but before every merge of a task that changed
  something, whether or not the base has moved, since the task's own tree never
  ran it; the check after each task still runs the check. A lane with only a
  `merge_check` checks nothing after a task, and runs it before each merge.
  `hansa show`, `hansa status` and what the coordinator is told name the
  command that ran.
- **Workers are told.** Workers and verifiers on a lane with a merge check of
  its own are told that it runs before merging, not after their task.
- **Trying it.** `hansa lane try L --merge-check` runs the lane's setup and the
  merge check's command once where tasks run, under its time limit, with no
  worker, and prints how each ended; `hansa lane try L --merge-check --log`
  prints each step's whole output of the last merge-check try, keys removed.
- **Conflicts.** A conflict lists each conflicting file and the lines where the
  two sides meet, with the base and task named alike in the legend and markers.
  Even a direct merge with no check saves its failure in the task's
  `merge_check_result` and a `merge_failed` event. `hansa show ID` keeps when
  that attempt failed, the files and the conflict advice. `hansa status`
  describes a direct failure as a merge that could not be made; no check ran.
  After a later merge succeeds, `hansa show ID` keeps the earlier failure
  without its `Next:` advice.
  Settle it with `hansa retry ID --update "<how to settle
  it>"`: the follow-up continues from the task's branch with the current base
  merged in; where that conflicts, the worker finds the conflict markers in the
  files it is told about and settles them by editing, and hansa's commit
  completes the merge. Redo the whole change with `--fresh` only when the old
  work is no use.
  When Git refuses a merge without leaving conflicted files, hansa keeps Git's
  error and says nothing was merged. A file in the way belongs to the checkout's
  owner: the owner moves or commits it, then runs `hansa merge ID` again.
  This does not call for a worker to retry with `--update`.

### Sending a task back

`--lane L` sends the follow-up to a work lane on the same repository and current
base branch as the task's own lane; that own lane must still be on the desk and,
if the task recorded its repository, still on that repository, or give the work
again with `hansa add --lane L`.

`hansa retry ID "<what to change>"` queues a follow-up with a new id from the
earlier task's last commit; the earlier task becomes replaced. Its title keeps the earlier
task's own title whole, followed by ` (retry of ID)`, naming only the immediately
earlier task; another follow-up replaces that suffix. The follow-up's worker gets the
original task, one line per earlier round (its id, how it ended, the start of
its note), this round's note, the last 6,000 characters of the previous report and the standing
verification's report, with its verdict. Earlier notes are not carried in its text, so
what still holds of them is said again in the new note. Each round's note is
kept on its own beside its task, as `note.md` in the task's folder (keys
removed, as from what else hansa writes there).

When retry stops a queued or running verification, its record names the task and
the follow-up that replaced it. Retry prints “Verification V on lane L was stopped
because it was checking work the follow-up replaces, so run `hansa verify NEW`
once NEW ends.” The command includes `--lane L` when plain `hansa verify NEW`
would choose a different lane using the current settings and queue, with the
stopped verification out of the way. The earlier-round line says the verification
was stopped before a verdict; a verification with no verdict is never called "verified by".

A change holding a key hansa knows cannot continue from its commits: an ordinary
retry or `--update` keeps that key in history and would be refused at merge again.
Hansa refuses these retries before queuing; use `hansa retry ID --fresh "..."` to
redo the change from the base without the key. This check is needed while known
keys in a change's history prevent merging, even if later commits remove them.

The follow-up keeps the earlier task's model unless `--model M` overrides it. As with
`hansa add --model M`, it is recorded on the new task and applies only when a Claude subscription
provider runs it; other providers use their own model. Both commands print the same note about
that limit. `--effort E` overrides the inherited effort separately.

A done, failed, closed or cancelled task becomes replaced, so it can be sent back once; a second `hansa retry` of it is
refused and names the follow-up to send back instead. A merged task stays merged: each
`hansa retry` of it is new work on top of that merge, and it can be sent back more than once.
`hansa merge`, `hansa verify`, `hansa cancel` and `hansa close` also refuse a replaced
task and name the follow-up to use instead. If that follow-up was also replaced, all five
commands name the last follow-up, so using it does not lead to another replacement refusal.
The lookup stops before revisiting an id if damaged replacement records form a circle;
keep this guard while following stored replacement links.

A follow-up cancelled while still queued, before it ever started, gives the task it replaced back
as it was (waiting for review, failed, closed, or cancelled), and `hansa cancel` says so, using
`restored to closed` for closed work; `hansa retry` of
the cancelled follow-up is then refused and points to that task. A follow-up the machine kept from
starting (`next:` says `hansa retry` it once the machine is fixed) has no commit of its own; its
retry starts where it would have started, the earlier task's last commit, and is given that
earlier task's report and, if the never-started round has no standing verification, the
earlier task's standing verification report. Closing that verification because the earlier
task was replaced does not discard its verdict or report.

A verification of a follow-up judges each ask in the original task together with
this round's note, which restates what still holds of earlier rounds' notes and
takes precedence where they differ, against the whole change.

`hansa show` of a follow-up says which round it is, the earlier rounds' ids,
oldest first, and how many of them a verification found do not hold. When a
verification of a follow-up finds that it does not hold, and that is the second
such verdict in its rounds or more, `hansa show` and what the coordinator is
told add: "This task has not held N times. Before sending it back again,
first reread what the task asked (it may ask for too much or get a fact wrong),
then rethink it: make it smaller, ask for less, or start again from the base."

The worker is told that hansa runs the lane's check after it ends, with the
command, so it runs only the tests related to its change. A verification is
told the command of the task's last check and how it ended, and that the whole
check need not be run again unless it needs to.
A verification's scratch changes are kept under `refs/hansa/scratch/ID`, leaving its worktree clean
and the shared stash alone; `hansa show ID` gives the `hansa git` command to read them, and the daily
trim removes the ref 30 days after it ends. When git cannot keep them (the ref is locked, say), the
verdict stands and `hansa show ID` says the scratch changes could not be kept, with git's words.

When hansa cannot commit a worker's work as the run ends (a locked git index, or any other git error
there), the task fails: "hansa could not commit the work: " and git's first line. `hansa show ID` gives
all git said and the command that reads the work, which hansa keeps under `refs/hansa/kept/ID` (made
without the worktree's index, so a locked one does not stop it). The lane's next task starts clean:
if git could not clear the worktree then, that task clears it, as the work is kept. `hansa retry ID`
works as for any failed task: it starts from the base, since the work was never committed.

Anything else a task finds in its lane's worktree when it starts is set aside in `git stash`, named
"hansa: left over before ID". That task's `hansa show` says so: the stash commit, the last task that
ran in that worktree, and the `hansa git` commands that show the changes and the new files.

#### Going on in the earlier conversation

Where it can, a follow-up's worker goes on in the earlier task's conversation instead of reading the
code and the task again from nothing. It does when all of these hold, whatever way the earlier task
ended (done, failed, at a ceiling, cancelled):

- the follow-up starts from the earlier task's last commit (plain, or with `--update`; of an earlier
  task that left no commit, the commit it started from), not from the base (`--fresh`);
- it runs on the earlier task's lane, on the provider and with the model of the earlier task's last
  run (`--lane L`, a resting first provider or another model start a new conversation: other eyes on
  the same commits);
- that run was not on the Codex or Antigravity adapter, and its conversation record is still on this machine (Claude
  Code removes old ones, by default after 30 days);
- it is the follow-up's first run: a try hansa starts again by itself goes on in its own last try's
  conversation instead ([below](#a-try-hansa-starts-again-by-itself));
- the installed Claude Code lists `--resume`, `--fork-session`, `--session-id` and
  `--system-prompt-snapshot` in its help text, which hansa reads once per server start (an older
  version without them gets a new conversation; the task does not fail for it);
- hansa could save the list of the earlier conversation's rows that the follow-up's record copies (a
  full disk, say): without it the follow-up's numbers would count the earlier task's again.

A verification never goes on in a worker's conversation, nor a follow-up in a verifier's
([A repeated verification](#a-repeated-verification) goes on in the earlier verification's). A follow-up
of a follow-up that went on goes on in that follow-up's own (forked) conversation; its numbers and notes
are still its own part only. A new conversation is started instead when one of the above does not hold,
and once when the continued start ends within two minutes on an error, with no reply, because Claude
Code could not go on in that conversation (it could not find it, or it is too long): the task is queued
again at once, in a new conversation, without using a try, and `hansa show` says why.

A follow-up that goes on gets a conversation of its own, forked from the earlier one (`claude -p
--resume <earlier session> --fork-session --session-id <new>`), with its instructions written for the
new task (`--system-prompt-snapshot off`): its time limit and start are its own. Before its task text
its first message says that it goes on, in a new task, from its earlier conversation; the new task's id
and branch, and the commit hansa made of what it had left (or, when it left nothing to commit, that
it did not and where the branch starts), where the worktree now is; that other tasks
may have used the worktree in between, so files git does not track may be gone or different; that its
temporary folder is a new, empty one (the path) and nothing it had running is running; and to look
(`git status`, `git log`) before relying on memory. With `--update` the same message says which base
was merged in and which files conflict.

`hansa show ID` of a follow-up says `conversation: continued that of task P`, or `conversation: a new
one, as ...` with the reason. The forked record begins with copies of the earlier conversation's rows,
under the uuids they have there; hansa keeps those uuids beside the task (`forked-rows.json`) and leaves
those rows out of all it reads of the follow-up's record (tokens, replies, last note, notes at a
ceiling, work left running, a lost run's numbers). Claude Code's answer to such a run counts the
earlier conversation's tokens and cost in as well; hansa takes them off, so `hansa cost` counts each
token once. The earlier task's record stays as it was.

#### A try hansa starts again by itself

A task or verification hansa queues again by itself after its try was cut off (a dropped connection, a
kill by the system, a usage limit, a lost login) goes on in that try's conversation the same way, in a
forked session of its own, when it runs on the same lane, provider and model, that try reached the model,
and a worker starts from what that try left; its first message says why that try ended, where its work
is now (a verification's scratch changes: `refs/hansa/scratch/<id>`), that the call it was in did not
finish and that its temporary folder is a new one. Otherwise, or once more when Claude Code cannot go on
in it, it starts a new conversation without using a try for that, and `hansa show` says which and why.

#### A repeated verification

`hansa verify ID` of a task verified before goes on in the earlier verification's conversation the
same way, whatever way that one ended (with any verdict, at a ceiling, with or without the report it
wrote after the stop, failed, cancelled), under the same conditions: the new verification's first
run, on the earlier one's lane, provider and model, not on the Codex or Antigravity adapter, with its record still
there and the switches listed. Of several earlier verifications of the task it goes on in the latest
one that meets them. `--lane L`, a verify lane that took it, another provider or model start a new
conversation: other eyes on the same change. A verification goes on only in an earlier verification
of the same task: never in a worker's, and a verification of a follow-up (a new task id) starts a
new conversation though the earlier task was verified. A verification queued by `--verify` goes the
same way.

Its first message says that it goes on, in a new verification, from its earlier conversation; the
new verification's id and the task and commit it verifies; that the worktree is clean again at that
commit, and what it had changed there for its checks is not in it but kept under
`refs/hansa/scratch/<earlier id>` (git can show it); that its temporary folder is a new, empty one
(the path) and nothing it had running is running; and that its instructions, time limit included,
are the new verification's. Then what the coordinator asked it to look at (`hansa verify ID "..."`),
or, with no such note, to go on where it stopped, with what it had not reached, and to end with its
verdict on the whole change. Its task text is not sent again. `hansa show` of the verification says
`conversation: continued that of verification V`, or `conversation: a new one, as ...` with the
reason (the first verification of a task has no such line). Its numbers, notes and leftovers are its
own part only, and its verdict is read from its own answer, never from the earlier verification's
rows its record copied.

If the latest verification ran on Codex or Antigravity, a new verification on that same lane
gets the last 6,000 characters of its report and judges each defect for itself. A verification
on another lane gets a fresh look, and a blocked or missing report is never passed on.

## What work costs

Cost figures use Claude Code's own token counts. A subscription is billed
monthly, so the figures show what the tokens are worth. `hansa cost` gives them (`--days N` or `--since HH:MM`;
`--by day`, `seat`, `lane`, `task`, `goal`, `model` or `provider`; `--json`, with
`--rows` for every row). A task's turns and tokens are recorded when it ends.

`--days` defaults to 7 and accepts 1 through 36500. The upper limit keeps
calendar conversion and work charts bounded; it can be raised if longer windows
are needed. `--since` overrides that window: `HH:MM` is today, or the same local
clock time on the previous calendar day when still ahead, including across
daylight saving changes. It also accepts `YYYY-MM-DD HH:MM` (or `T` between date
and time). A start outside the current year includes its year in the heading.
In JSON, `since` is the effective start as Unix seconds and `days` is `null`
for an explicit `--since`; `window` is its readable label. These fields also
describe `--turns`. `--rows` requires `--json`.

In the cost totals and breakdowns, positive amounts below one cent print as
`<$0.01`; `$0.00` means zero. The total sums the unrounded values and is rounded
once for display, so adding independently rounded displayed rows can differ.
JSON keeps the unrounded dollar values.

Each report prices past and recent usage at today's rates. Hansa first checks
the desk's table (edited on the page), then the account's `prices.json` beside
its list of desks. In each table it tries the exact model name, then drops a
final `-YYYYMMDD`. A desk price for `model` therefore wins over an account price
for `model-20260101`. A zero price counts. Status, goals, turns and the page
use the same order.

When the account file exists, `hansa explain` shows its path and both price
counts. `hansa cost` names the models priced from it and explains any file
problem or skipped entry. These appear in JSON as `account_priced_models`
and `account_price_problem` when applicable. In `--json --rows`, `priced_by`
is `price table` for the desk and `account price table` for the account.
A missing file adds nothing to the output.

`hansa init` saves only the built-in prices the account lacks. For a desk
with no `prices` key, built-in prices apply after the account's. An empty
desk table turns off those defaults.

When no table has an entry for a Claude model, workers use Claude Code's
recorded list-price total for the run. This fallback follows the model even if
its provider was renamed, removed or changed kind. A worker's run without a
recorded figure stays unpriced; so does a follow-up's run that went on in its earlier task's
conversation, whose tokens hansa reads from its record, which holds no dollar figure of Claude Code's.
The coordinator's own usage and its helpers need
a table entry because their session records have no recorded dollar figure.
Other models without an entry stay unpriced; a third-party model's placeholder
dollars are never used.

`hansa status` shows the worth of the priced worker tokens in the last 24 hours
and counts any tokens with no price yet, pointing to the principal's prices on
the page. If none have a price, it shows no dollar value. `hansa cost` shows
`no price` in place of dollars for a wholly unpriced row; a partly priced row
shows its priced worth and how many of its total tokens have no price.
An unpriced JSON usage row has `usd: null` and
`priced_by: "no price"`.

To say what one job cost, note the time `hansa status` shows when it starts,
and run `hansa cost --since HH:MM --by seat` when it is done. Spend no turns on cost.

The coordinator's own session, with its helpers, is counted only when it runs
with the workers' Claude login (the same config folder), because only then are
its session records where hansa reads them. What the coordinator costs is
everything spent in its working folder. Every session started in the desk's
own folder counts, as `hansa coordinator` starts it there. For a coordinator
started in another folder (one `hansa up` started there, or `hansa notify on`
recorded), each hansa command run in the session the start record names notes
the id Claude Code gives the command, and the login folder it runs with, in
`.hansa/coordinator-sessions.json`. A compaction keeps the id; after a `/clear`
the session's next hansa command notes the new one. The folder the noted
sessions ran in, found by where their records are, is the working folder: every
session recorded there under the workers' login counts as the coordinator's,
noted or not, its helpers as helpers, for its turns since the desk began (the
desk's first event); sessions in other folders do not. When the noted sessions
move to another folder, the old folder counts up to when hansa noted the first
session in the new one, and the new one from then on; a noted session counts
whole since the desk began, wherever its records are. Until a session is noted
(the desk's own folder counts all the same), and when the coordinator runs
with another login, as another user (root on a Linux server: [On a Linux server](linux-server.md)),
or its records cannot be read or found, `hansa cost`, `hansa cost --turns` and
the page say it is not counted, and why.

The coordinator has no lane or task, so in `--by
lane` and `--by task` its usage is a row of its own, `(coordinator)`: in every
view the rows add up to the total. `hansa cost --turns` shows the
coordinator's own usage turn by turn (what started each turn, its steps, the
conversation's length at its first step, its worth and the tools it called;
then totals by what started them; no message text), which shows where its
money goes. A turn's time runs from its first step in the window to its last;
`hansa cost` gives the coordinator's turns and that time over the window.

## Task states

`hansa wait [ID ...]` returns when a watched task ends. With no IDs, it watches all queued,
running and merging tasks. When dispatch is paused or under a disk or memory floor, it returns
at once with the reason only if every watched task is queued; running and merging tasks are
still waited on, even if queued tasks are watched alongside them. With no tasks to watch, or
with `hansa serve` not running, it returns at once. For a stopped server, it gives the command
to start that desk.

For an ended verification, its line includes the verdict. Ordinary tasks keep
their usual completion line.

When a still-queued task waits for a provider, its `ID queued` line includes the
same waiting reason as status. Provider rests do not make wait return sooner;
the timeout and the conditions above still apply.

While the lane's setup runs, status and show name it and show its elapsed minutes instead of saying the
model has not replied. Once setup completes, model progress is shown as above.

A queued task with an available lane and provider still needs a concurrency slot. Status, show and the page
say how many slots are occupied and name `hansa concurrency`; status JSON uses `waiting_code: slot`.
A merge check also waits for a slot, including when it uses the task's own lane; status and the merge reply
say so.

`hansa help states` prints this section.

| State | What it means |
|---|---|
| `queued` | waiting for a free lane and a ready provider |
| `running` | a worker is on it, or hansa is running the lane's check on its work |
| `done` | the worker finished; waiting for the coordinator's review (`hansa show` / `hansa merge` / `hansa retry`) |
| `merging` | `hansa merge` is checking it, as the base's tip is not in the task's recorded head or the lane has a `merge_check` of its own: merged onto the base as it is now, with that `merge_check` (else the lane's check) run there; it merges if that passes. Or it needs no check (a task with no commits never does) and waits behind other merges on the same repository and base, or a release running there |
| `failed` | the run ended with an error; `hansa show` says why. `hansa retry` sends it back; `hansa close` puts it away (a task becomes cancelled, a verification stays failed), and `hansa show` still says why it failed |
| `merged` | merged into the lane's base branch |
| `cancelled` | stopped or closed on request |
| `replaced` | a follow-up task took its place |
| `blocked` | its provider's safety check stopped the run: it is over, nothing tries it again, its output is set aside where this session does not read, and a to-do is open for the principal |

[To-dos that can still stop a `merging` task when its check passes or its wait ends](#merging-the-merge-check-and-conflicts)

A process hansa cannot look at is not taken as ended: only a lookup that says there is no such process (`ESRCH`), or a start time that reads differently from the one hansa saved, counts as gone. `EPERM`, `EACCES`, `EIO` and other errors leave the run as it is. A task an earlier server left `starting` fails after five minutes if hansa still cannot read the process list, as before; its lane then takes no other task until a look that works finds no process of that run. `hansa status` says why on the lane's line, and a queued task waiting for that lane says the same.

A task that cannot start for a reason of the machine or of its lane, not its own, stays `queued` (no try used), and the lane waits, as for a sandbox that cannot start: `hansa status` shows the lane as `UNABLE TO RUN` with the reason in one line, and the queued tasks waiting for it say the same; `hansa show` (the task that met it) and `hansa explain server` give the whole reason. The coordinator is told once for each lane and reason. The tasks start by themselves once the cause is gone, with no `hansa retry`:

| Cause | Lanes that wait | When the tasks start |
|---|---|---|
| no `claude` where `hansa serve` looks | every lane that takes work | once `hansa serve` finds it (install Claude Code on its PATH; `HANSA_CLAUDE` is read as `hansa serve` starts, so after setting it, restart `hansa serve`) |
| `HANSA_CLAUDE` names a file that does not exist or cannot be run | every lane that takes work; no other `claude` runs in its place | once that file can be run, or after `hansa serve` is restarted with `HANSA_CLAUDE` set right or unset |
| the lane's repository folder is not there (moved or removed) | that lane | once the folder is there again; if it was moved or renamed, cancel or close the lane's tasks (`hansa cancel`, `hansa close`), then `hansa lane remove L`, then `hansa lane add L --repo NEW_PATH`, then queue the tasks again: they do not carry over, and start in a fresh worktree ([a lane's repository moved or renamed](desk.md#a-lanes-repository-moved-or-renamed)) |
| git cannot prepare the lane's worktree (a file in it git cannot read, say) | that lane; the others go on | `hansa serve` tries again every minute; they start once git can prepare it |

If a nonempty `HANSA_CLAUDE` names a missing or unrunnable file, `hansa doctor`
reports a failed Claude Code row with the value and remedy; the same reason
appears in `hansa status`, in `hansa coordinator`'s `hansa: ...` error (exit 1),
and in failed `hansa ping` and page provider Check results, without substituting
another `claude`.
Empty or unset `HANSA_CLAUDE` keeps the usual PATH lookup.

A task that cannot start for a reason of its own (a file it was given is gone, say) fails, as before; `hansa show` then says to fix what kept it from starting first, then `hansa retry ID`.
