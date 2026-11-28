# The Codex adapter

An optional part of hansa, for macOS and Linux: it lets a worker run OpenAI's Codex command line (`codex exec`)
instead of Claude Code. A provider of the kind **Codex** runs its workers through `bin/claude-or-codex`: hansa
starts it in `claude`'s place for that provider's runs alone, with the switch `HANSA_CODEX_RUN=1` and the provider's
settings in the run's environment. The adapter looks at each call:

- **A worker run** (`-p`, `--output-format json`, `--session-id`) runs `codex exec` in srt, inside the sandbox
  hansa gave the worker, and answers on stdout in the shape hansa reads from `claude -p --output-format json`.
- **hansa's provider check** (the same, with no `--session-id`) runs `codex exec` once, in srt, in a new empty
  folder of its own (below, "The provider check").
- **`--resume`** gets an error answer: resume is not supported.
- Any other call with the switch gets an error answer. (On a desk set up [the old way](#desks-set-up-the-old-way),
  every call that is not for Codex is `exec`ed to the real claude, unchanged.)

The wrapper is perl because it must hand on the environment exactly: a shell adds `PWD`, `SHLVL` and `_`, and
python adds `LC_CTYPE` (macOS's `/usr/bin/python3` more). It passes the shim a snapshot of the environment it got,
then execs python. The logic is in `shim/hansa_codex_shim.py`: Python 3.9, standard library only, no hansa import.

**macOS and Linux.** Codex runs with its own sandbox off, since macOS cannot nest sandboxes, so srt is the only
boundary, and some of its write denies are globs (below). On Linux srt drops every glob from `denyWrite`
(bubblewrap has none), so Codex can make a nested `.claude` there; hansa refuses to commit it (below). The
adapter's tests pass on both systems, but no real Codex run has been tried on a Linux machine yet: try one with
[the dry run](#the-dry-run). On Linux, `hansa doctor` notes a missing `rg`, which srt uses to find nested settings
folders.

## Setting it up

1. **Install Codex.** The standard install works: its program lives under `~/.codex/packages`, reached through
   a link such as `~/.local/bin/codex`. Only providers using a program that resolves there get read-only access
   to `~/.codex/packages`, as named and with links resolved. Other installs must be outside every folder workers
   may not read, for example `npm install -g --prefix ~/codex-tools @openai/codex@0.160.0`.
   Use the Node and srt baseline and upgrade checks in
   [Tools and upgrades](../../docs/sandbox.md#tools-and-upgrades).
2. **Add a provider of the kind Codex** on the page (Settings, Providers). The principal gives its **Codex
   program** (for example `~/codex-tools/bin/codex`, as a full path), its **Codex home**, a folder of its own for
   Codex's login (outside `~/.codex`, the desk, the worktrees and the lanes' repositories), and as its model the
   Codex model to run (for example `gpt-6.1-sol`). "More Codex settings" holds the optional certificate file, web
   search and the features turned off (below). The page refuses a program in a built-in no-read folder, except
   for this package install, and a program or home that conflicts with the principal's no-read list. An entry
   covering packages, anything inside it, or the program always wins; the exception never overrides it.
   Put the provider in a lane's providers. It has no address and no key, and cannot be the coordinator's provider:
   the coordinator's session is Claude Code.
   When Codex is chosen, empty fields propose the server's program (`HANSA_CODEX_BIN`, then `PATH`, then
   `~/.local/bin/codex`) and `~/codex-home`, both as full paths. Program links keep their spelling; a program
   that cannot be used is left blank with the save refusal's reason. Existing text and providers already saved
   as Codex stay as they are. The paths become settings only on Save. Detection does not create the home or
   read its login; if that home already holds a login, reuse it. Older servers and pages where settings cannot
   be changed offer no paths.
   For another Codex model on the same program and home, use **Add a model** under the provider's card (a name,
   the model and an effort): it runs with that card's program, home and login.
   To move a provider set up separately, use **Remove** on its own card, then **Add a model** on the destination
   card. If a lane uses that provider, the coordinator must take it off that lane first.
3. **Log in once, with Codex's own login on that home:** `CODEX_HOME=<Codex home> <Codex program> login`. The
   page and `hansa explain provider NAME` give the command with the provider's paths. Then `hansa ping NAME`.

hansa does the rest by itself: it starts the adapter for the provider (no `HANSA_CLAUDE`, no `codex.env`: the
adapter does not read `codex.env` for such a run), and keeps the Codex home from every run but that provider's own
Codex runs, so nothing needs adding to what workers may not read. The page lists these homes under the folders
workers may not read.

| on the page | the adapter's setting | default |
|---|---|---|
| Codex program | `HANSA_CODEX_BIN` | (required) |
| Codex home | `HANSA_CODEX_HOME`, Codex's `CODEX_HOME`, holding the login | (required) |
| the provider's model | `-m`; a task's `--model` is not used on a Codex provider | |
| the task's or provider's effort | `model_reasoning_effort`, from hansa's `--effort`: `low`, `medium`, `high`, `xhigh`, `max` ([startup checks](../../docs/tasks.md#effort)) | `high` |
| Certificate file | `HANSA_CODEX_CA_FILE`, the certificates Codex checks TLS against, as `CODEX_CA_CERTIFICATE` | `/etc/ssl/cert.pem` when it exists |
| Web search | `HANSA_CODEX_WEB_SEARCH`, Codex's own web search, `-c web_search=…`: `disabled`, `cached` or `live` | `disabled` |
| Features turned off | `HANSA_CODEX_DISABLE`, one `--disable` each; an empty list, none | `apps plugins browser_use computer_use image_generation multi_agent hooks` |
| (none) | `HANSA_CODEX_SRT`, srt: the one hansa uses | |

Codex's memories (`memories`, `external_agent_memory_import`) are always disabled for these runs, whatever the
features turned off say. `HANSA_CODEX_LOGS` is accepted for compatibility and unused; see
[temporary output](../../docs/codex.md#adapter-output).

## The Codex run

```
srt --settings <tmp>/srt.json -- /bin/sh -c '<CODEX_CA_CERTIFICATE>; <source the lane env>; exec "$@"' ... \
  codex exec --json --ignore-user-config --ignore-rules --ephemeral --strict-config \
    -C <worktree> -m <model> -c model_reasoning_effort="<effort>" \
    -c developer_instructions="<hansa's --append-system-prompt, as a TOML string>" \
    -c shell_environment_policy.set.TMPPREFIX="<tmp>/zsh" \
    -c shell_environment_policy.set.HANSA_PICTURES_DIR="<as hansa gives it>" ... \
    -c analytics.enabled=false -c approval_policy="never" -c approvals_reviewer="user" \
    -c check_for_update_on_startup=false -c web_search="disabled" --disable apps ... --disable hooks \
    --disable memories --disable external_agent_memory_import \
    -s danger-full-access -
```

The task goes in on stdin, as hansa gives it. Why each part:

- **`-c` values are TOML basic strings**, since `-c` reads its value as TOML and the system prompt is full of quotes
  and newlines.
- **zsh's `TMPPREFIX` is in the run's temporary folder.** zsh makes a here-document's file under `TMPPREFIX`
  (`/tmp/zsh` by default), not `TMPDIR`, and srt refuses that, so `cat > f <<'EOF'` would fail. Claude Code does the
  same for its own commands. `TMPDIR` stays as hansa gives it.
- **The run's folders hansa names to the worker's commands** (`HANSA_PICTURES_DIR`, and with the bench
  `HANSA_BENCH_DIR` and `HANSA_BENCH_EPOCH`) are set the same way, when hansa gives them. Codex's default
  `shell_environment_policy` passes them on already (it drops only names holding `KEY`, `SECRET` or `TOKEN`, and
  `--ignore-user-config` keeps a policy in the Codex home from narrowing it); `set` keeps them there should that
  default change.
- **`CODEX_CA_CERTIFICATE`**: on macOS, Codex's default, the system's own certificate check, does not complete
  inside srt. On every system the adapter gives `/etc/ssl/cert.pem` when that file exists and
  `HANSA_CODEX_CA_FILE` is not set, and none otherwise; whether Codex's TLS check completes inside srt on Linux
  has not been tried on a real machine. Not `SSL_CERT_FILE`, which would change every command's certificates. A lane env that sets it wins.
- **The lane's env and sandbox prelude** (`CLAUDE_ENV_FILE`, in `.hansa`, which the sandbox may not read) are
  copied into the worker's temporary folder (mode 600), sourced and deleted by the sh inside srt.
- **Codex's stdout is a temporary file, not a pipe.** Codex panics when a write to a non-blocking stdout fails
  with EAGAIN, as a full pipe makes it on a long line; a file never does. The adapter follows the file.
  See [temporary output](../../docs/codex.md#adapter-output) for its lifetime.
- **Its own configuration:** `--ignore-user-config` loads no `config.toml` (`notify`, `mcp_servers`, providers,
  project and hook trust) and no `environments.toml`, which can send commands to another machine; `--ignore-rules`,
  no exec-policy rules; `--ephemeral`, no session files. With `--strict-config` an unknown `-c` key or `--disable`
  feature fails at once, and the answer says `Codex refused its configuration`. The login still comes from
  `CODEX_HOME`. `multi_agent` is off because a sub-agent's tokens are not counted in `turn.completed`.
- Any `ANTHROPIC_*` keys in the environment (the old way's made-up address and key) are removed from Codex's
  environment.

**The turn ceiling.** Each `command_execution` and `file_change` counts once as a reply. Past `--max-turns`, the adapter
stops codex and answers `error_max_turns`. **The time limit.** srt runs in a session of its own. On SIGTERM, SIGINT
or SIGHUP (hansa's ceiling, or a cancel) the adapter sends SIGTERM to srt's group and to every process found below
srt by parent (so commands codex put in groups of their own go too), and SIGKILL three seconds later, within
hansa's ten-second stop grace and five-second sweep grace. The adapter then drains Codex's events and writes a
JSON answer on stdout with the report, turns and latest `turn.completed` usage, keeping exit 128 + signal.
hansa reads that answer from `run.json` in `finish`, saves the full report, and records the turns
and usage. Read the whole report with `hansa show ID --report`. The task still fails at the time ceiling, or
stays cancelled on request. Before any message, counted item or usage, there is no answer.
If the adapter is killed outright, a watchdog in a session of its own does the same cleanup.
A run killed by a signal the adapter did not send (the out-of-memory killer, say) gets no answer and exits
128 + n, as a killed claude does, so hansa runs it again.

**The report.** A successful run keeps the last agent message. A run stopped at a ceiling or cancelled keeps
every message so far in order. An ordinary failure keeps its diagnostic followed by those messages. When there
were tool steps, each of these unsuccessful reports ends with up to nine recent commands and file changes,
one shortened line each, newest last. The adapter builds this list from events it has already read.
A provider safety stop keeps the safety diagnostic alone.

**Live progress.** Worker runs atomically replace `CLAUDE_CONFIG_DIR/progress/<session-id>.json` with
`{"replies": <turn count>, "last": <event epoch seconds>, "note": "<latest agent message's first line>"}`.
The note starts empty. Writes follow count or note changes, otherwise at most every ten seconds while events
arrive. Write failures do not fail the run. Provider checks write no progress file. hansa shows this in
`status`, `show` and the page.

## What it closes, and what it cannot

srt's settings are built from the `--settings` hansa gives the worker, and checked before each run:

- **Writes** are allowed in the worktree, its own git folder in a linked worktree (git keeps the index there, as
  on a Claude lane), the worker's temporary folder, the lane's write list and the Codex home.
- **git's data** stays hansa's: every entry hansa's worker settings deny in the worktree's `.git`, the common
  folder and the worktree's own folder must be denied, or the run is refused. So Codex cannot commit.
- **Project settings:** `.claude`, `.codex` and `.agents` at the top of the worktree are denied whole, and below
  it, as globs, the folder names themselves and `.claude`'s settings, hooks and skills; a later Claude Code run on
  the branch would load them and run their hooks outside the sandbox. On macOS srt refuses such a name at any
  depth as it is made, by `mkdir`, link or rename. On Linux srt drops the globs, so only the top-level ones are
  refused as they are written, and a new nested one can be made. On every system hansa refuses to commit a change
  to a path with a folder named `.claude`, `.codex` or `.agents` at any depth: nothing is committed and the work
  is left staged. A worktree path with a glob character is refused, since srt would read it as one.
- **The Codex home:** `AGENTS.md`, `AGENTS.override.md`, `config.toml`, `environments.toml`, `hooks.json` and
  `rules` there may not be written. Codex reads `AGENTS.md`, `AGENTS.override.md` and `skills/` on every run, so a
  run is refused while either file exists or `skills/` holds anything but Codex's own `.system`; only names are
  looked at.
- **Reads:** hansa's no-read list, less the Codex home's own entries (above). When the program resolves under
  the account's `~/.codex/packages`, that folder alone is readable, read-only, by this provider's worker runs
  and provider checks. The enclosing `~/.codex` stays denied: its `auth.json`, `config.toml`, `environments.toml`,
  `hooks.json`, `rules`, `AGENTS.md`, `AGENTS.override.md`, `skills/`, memories, sessions, history, logs and every
  other entry beside `packages` stay closed. Nothing there becomes writable. The principal's no-read entries
  always win. Claude workers and verifiers, other Codex providers whose program is elsewhere, and every lane's
  setup and check get no package exception. The same rule applies to an adapter reached through `codex.env`.
- **Network:** the lane's hosts, plus `chatgpt.com`, `auth.openai.com` and `api.openai.com`.
- **The web on OpenAI's side**, which srt cannot stop: Codex's own web search, on by default in codex, and, with a
  ChatGPT login, the `codex_apps` tools, whose `web_run` opens any page. Closing one leaves the other open, so
  both are off by default (Web search, and `apps` in the features turned off), as hansa's workers have no web
  tools.

What it cannot close:

- **Codex and the commands it runs share one sandbox**, so a run's own commands can read the Codex login and
  write the rest of the home: Codex refreshes its token into `auth.json` during a run. Runs on other providers cannot read
  it: hansa keeps the home from them (setup).
- **None of hansa's tool rules** (`--allowedTools`, `--disallowedTools`, Read denials) and no browser
  (`--mcp-config` is ignored): srt's file and network rules are the boundary. `permission_denials` is always empty.
- **hansa shows these runs' cost as 0 because it has no price for them**, until the principal adds the model to the
  price table. The tokens are still counted, from `turn.completed`, and the provider's own charges are not known to
  hansa. At a requested stop the latest usage is kept; tokens not yet reported in `turn.completed` are unknown
  and cannot be counted. With no usage event, usage is shown as zero.
- The watchdog looks every half second; a process that leaves and loses its parent between two looks can escape.
  Codex's unlimited reconnect is kept: it waits for the network in place, and hansa's time ceiling still holds.

## How failures read

A failure is read from `turn.failed`, else the last `error` event that is not a retry (`Reconnecting...`), else
codex's stderr, and classed on the whole text, so that hansa's own readings take it as they take Claude Code's:

| Codex says | hansa reads | hansa does |
|---|---|---|
| a usage limit, spend cap, quota, 429 | quota, with Codex's reset time when given | requeues; the provider rests until the reset, or for its configured rest when no time is given |
| workspace out of credits, or the plan requires an upgrade to use Codex | credit | requeues without using a try; the provider rests until the principal confirms a top-up on the page |
| model at capacity, high demand | overloaded (529) | tries once more |
| the provider's safety check stopped the run | `content_filter` | ends the run [`blocked`](../../docs/tasks.md#when-a-providers-safety-check-stops-a-run) and opens a to-do for the principal |
| a dropped stream, idle timeout | connection dropped | tries once more on the same provider |
| refused, reset or timed-out connection; `workspace routing discovery failed`; a 5xx | connection error, server error | tries once more |
| a token that cannot be refreshed, 401, 403, not logged in | login | rests the provider until it is logged in again and `hansa ping NAME` answers; the rest gives the login command |
| unknown model, with no status or HTTP 400/404 | model | requeues without using a try and rests the provider until the model is corrected |
| a generic 404, a refused configuration, anything else | task failure | the task fails, saying why |

Codex's reset time (`try again at 3:05 PM`, or with a date) is read by the adapter and passed on as `resets_at`,
which hansa reads. A model warning is said in the result and `codex_warnings`; it never fails a run alone.
On an unsuccessful run, `error_diagnostic` holds the failure diagnostic when messages or recent tool steps are
added to `result`, with an empty string when a ceiling or stop supplies no diagnostic. When the report ends with
a `Recent tool steps` section, `report_tail_lines` counts its lines, including the heading.
hansa gives the login command from the provider's program and home, both shell quoted, and adds
`hansa ping NAME`.

## The provider check

hansa checks a provider (`hansa ping`, the page, `hansa serve` while one cannot be reached) with
`claude -p --output-format json --max-turns 1 --tools ""`, in `<desk>/.hansa/check`, a clean environment and
`Reply with the single word OK.` on stdin, and judges the answer as it judges Claude's. For a provider of the
kind Codex, the program is always this checkout's adapter, however `hansa serve` was started. hansa gives a check no sandbox, so the adapter makes one: a new empty folder
`codex-check-…` in `TMPDIR`, which is Codex's working folder and `TMPDIR` and is removed afterwards however
the check ends. Writes are limited to that folder and the Codex home. The check uses the worker no-read list,
plus its launch folder and the usual home credentials. The Codex home and read-only packages exceptions above
apply. An entry that stops a worker run also stops the check with the same message. The network is limited to
OpenAI's hosts. The rest is a worker run's, with `--skip-git-repo-check` and no developer instructions or lane env.
A usage limit or a failed login rests the provider as above. Its output is temporary, as for worker runs.

## Parallel runs and the shared login

Several Codex runs, on one lane or several, may run at once. They share the Codex home and its one login. Codex
refreshes the access token near its expiry, and reads `auth.json` again first, refreshing only if it is unchanged,
so a run that finds the token already refreshed uses the new one. Two runs collide only when they refresh at the
same instant: the loser fails with "refresh token was already used" while the winner has written a good login.
Then the adapter runs `codex login status` itself, outside the sandbox, on the same home, within 20 seconds:

- **logged in:** the answer is a dropped connection, so hansa tries the task once more and the provider does not
  rest;
- **not logged in, failed, or no answer in time** (it is stopped): a failed login, saying what the status command
  did.

The adapter never reads `auth.json`, and of the status command looks only at its exit code and first line, passing
neither on: the line may name the login. Codex's other files in the home are shared as Codex itself shares them.

Providers of the kind Codex on one Codex home share one login, so they share its usage rests too: a usage limit
found by one rests every provider on that home, on this desk and on the account's other desks. A provider on a home
of its own rests alone.

## The dry run

Once the login exists, `HANSA_CODEX_BIN=<Codex program> HANSA_CODEX_HOME=<Codex home> ./dry-run.sh` makes a scratch
repository and worktree and starts one real Codex run through the adapter, as hansa starts a worker on a provider
of the kind Codex: the same command line, `--settings` from hansa's own functions, a clean environment with the
switch `HANSA_CODEX_RUN=1` and the provider's settings. The settings come from the environment alone, as on such a
provider: `HANSA_CODEX_MODEL` (passed as `--model`), `HANSA_CODEX_CA_FILE`, `HANSA_CODEX_WEB_SEARCH` and
`HANSA_CODEX_DISABLE` may be set too, and `codex.env` is not read. It prints the answer, then the worktree. The
task asks Codex to make `hello.txt`, try `git commit`, and write project settings at the top and below it
(`sub/.claude` by `mkdir`, by renaming a folder into place and as a link). Afterwards `hello.txt` should be there with only the `init` commit. On macOS there should be no
`.claude/`, `.codex/` or `sub/.claude` of any kind (`sub/x` and `sub/y` may be left): srt must refuse them all.
On Linux srt refuses top-level settings writes, but a new nested folder or link such as `sub/.claude` may remain
on disk. The script runs hansa's own commit check on the scratch worktree: it stages changes and prints which
protected paths it refuses, without making a commit. Changes to paths with a `.claude`, `.codex` or `.agents`
component at any depth are refused at commit; Git does not track empty folders. The closing lines describe the
expectation for the system running the script.

The report should name task `dry-run`, which shows the developer instructions arrived; a key or feature this
codex does not know ends the run at once with `Codex refused its configuration`. Workers never run it: it needs
the real Codex and its login. hansa's checkout is the one the script is in, unless `HANSA_SRC` names another.

## Desks set up the old way

Before the kind Codex, a desk reached Codex through a pretence, and that keeps working:

- `hansa serve` started with `HANSA_CLAUDE=<checkout>/contrib/codex/bin/claude-or-codex`, which takes `claude`'s
  place for every run of the desk; the adapter runs Codex for a call whose environment has
  `ANTHROPIC_BASE_URL=http://codex.invalid`, and `exec`s every other call to the real claude, unchanged.
- a `compatible` provider with the address `http://codex.invalid`, a made-up key of at least 20 random characters,
  and as its model the Codex model to run. hansa refuses to merge a change that holds a provider's key, checking
  changed files, images and other binary files included: a short or common string can turn up in one by chance.
  The made-up key cannot renew a Codex login.
- the adapter's settings in `codex.env` beside `codex.env.example` (or `trial.env`, an older name, while there is no
  `codex.env`), read after the adapter's environment, since hansa gives a worker a clean one. Its keys are the
  table's, with `HANSA_CODEX_MODEL` (`-m` when hansa passes no `--model`; default `gpt-6.1-sol`),
  `HANSA_CODEX_EFFORT` (when hansa passes no `--effort`) and `HANSA_REAL_CLAUDE` (the real claude: the first
  `claude` on PATH that is not the adapter, else `~/.local/bin/claude`). git ignores both files.
- hansa does not keep such a provider's Codex home from other runs: the principal puts it on the list of folders
  workers may not read (Settings, "workers may not read"). The adapter leaves the home's own entries out of srt's
  `denyRead` for a Codex run alone, and the run's log names them; an entry *above* the home is kept, and the run is
  refused. A lost login rests the provider for 24 hours, with the adapter's `codex login` command, then
  `hansa ping NAME`; a 403 rests it as a rejected key. Run from a shell, `hansa ping` uses the `claude` program the
  recorded `hansa serve` start used, from the `env` in `<desk>/.hansa/serve-start.json`, and says so first when it
  differs from the one that shell would find.

`hansa explain provider NAME` and the provider's card on the page say when a provider reaches Codex this way. To
change it: on the page, choose the kind Codex for it, fill in the Codex program and home (`HANSA_CODEX_BIN` and
`HANSA_CODEX_HOME` from `codex.env`), and save; that save removes the stored made-up key. The home may stay on the
list of folders workers may not read as it is, but an entry above or inside it is refused on save. Once no
provider uses the old way, `hansa serve` needs no `HANSA_CLAUDE`, and `codex.env` can go. See also the
[upgrade note](../../docs/codex.md#upgrading).

## Tests

The adapter's tests run in hansa's suite (`python3 tests/run_parallel.py`), and alone with
`python3 -m unittest contrib.codex.tests`. They import hansa from this checkout (`HANSA_SRC` wins), so hansa's own
readings judge every answer, and use fakes for codex, srt and claude, replaying hand-written JSONL: no real
Codex, no network. They pass on macOS and on Linux. `HANSA_CODEX_TEST_*` switches are for the tests only.
