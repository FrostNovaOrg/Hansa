# The Antigravity adapter

An optional part of hansa, for macOS: it lets a worker run Google's Antigravity command line (`agy`) instead of
Claude Code. It is shaped as [the Codex adapter](../codex/README.md) is. hansa starts `bin/claude-or-agy` in
`claude`'s place, with the switch `HANSA_ANTIGRAVITY_RUN=1` and the provider's settings in the run's environment.
The adapter looks at each call:

- **A worker run** (`-p`, `--output-format json`, `--session-id`) runs `agy` in srt, inside the sandbox hansa gave
  the worker, and answers on stdout in the shape hansa reads from `claude -p --output-format json`.
- **hansa's provider check** (the same, with no `--session-id`) makes no model call (below, "The provider check").
- **`--resume`** gets an error answer: resume is not supported.
- Any other call with the switch gets an error answer. Without the switch, every call is `exec`ed to the real
  claude, unchanged.

The wrapper is perl for the same reason as the Codex adapter's: it hands on the environment exactly. The logic is
in `shim/hansa_antigravity_shim.py`: Python 3.9, standard library only. It imports neither hansa nor the Codex
adapter; what it shares with the Codex shim is copied.

A provider of the kind `antigravity` is added on the page (Settings, Providers); setting it up is in
[Antigravity](../../docs/antigravity.md). hansa passes that provider's settings to the adapter, which reads these
from the run's environment:

| setting | what it is |
|---|---|
| `HANSA_ANTIGRAVITY_BIN` | the path of `agy` |
| `HANSA_ANTIGRAVITY_HOME` | the workers' home: `agy`'s `HOME`, which keeps its sign-in |
| `HANSA_ANTIGRAVITY_SRT` | srt (the one hansa uses; else the first on `PATH`) |
| `HANSA_ANTIGRAVITY_READ_POLICY` | from hansa: the account's home and the folders workers and checks may not read |

## What it needs

- **macOS.** Every measurement behind the adapter was made on macOS with `agy` 1.5.14.
- **`agy`, signed in under a folder kept for workers.** Make a folder for the workers' home outside your own home's
  `~/.gemini`, the desk, the worktrees and the lanes' repositories, and sign in there once:
  `HOME=<workers' home> <path of agy>`, which opens `agy` for signing in. A run whose sign-in has gone says so with
  that same command, and hansa rests the provider until a check passes.
- **`localhost` on [the lane's network list](../../docs/sandbox.md#a-lanes-network-list).** `agy` opens a local port when it starts, and srt on macOS allows
  that only with local binding, which hansa turns on for a lane that lists `localhost`. Without it the adapter
  refuses to start a run and says so. What that opens: the lane's commands can reach every service listening on the
  machine's loopback, not only `agy`'s own port. The provider check, which runs no command of a model's, allows
  local binding in its own sandbox by itself.

The sandbox lets `agy` reach `daily-cloudcode-pa.googleapis.com`, `www.googleapis.com` and `oauth2.googleapis.com`
besides the lane's list. Of the workers' home a run may write only `.gemini/antigravity-cli`,
`Library/Application Support/antigravity` and `Library/Caches`.

## The run

`agy --output-format stream-json --dangerously-skip-permissions --model <model> [--effort <effort>]
--print-timeout 86400s --log-file <tmp>/agy.log`, in srt, with the task on stdin after hansa's standing
instructions. A model id that already ends in its level (`gemini-4-neon-high`) gets no `--effort`: the name
decides, and `agy` refuses an effort that names another level. A name without one (`gemini-4-neon`) gets hansa's
effort, and `agy` runs the id with that level.

In a worker's run, `agy` and the commands it runs get the run's temporary folder as `TMPDIR`: it exists, the
sandbox lets them write it, and it is removed with the run. (The provider check and the quota call after a run
start srt without `CLAUDE_CODE_TMPDIR`, so `agy` gets srt's default there.) srt sets its child's `TMPDIR` from its own `CLAUDE_CODE_TMPDIR`, or to
`/tmp/claude` when that is unset, whatever `TMPDIR` it was given. So the adapter starts srt with
`CLAUDE_CODE_TMPDIR` set to the run's folder and removes it again before `agy` starts. The run's folders hansa
names to a worker's commands (`HANSA_PICTURES_DIR`, and with the bench `HANSA_BENCH_DIR` and
`HANSA_BENCH_EPOCH`) reach `agy` and its commands when hansa gives them.

The run is stopped at hansa's turn ceiling and on a stop signal, with everything `agy` started; its stored
conversation is deleted from the workers' home however it ended. Each tool step counts once toward `--max-turns`
and as a reply in `hansa status`, except `command_status` steps that poll a running command. Unrecognized tool
kinds count too.

A successful run keeps `agy`'s last message. The adapter uses `agy`'s combined response if it has no streamed
message with text. A run stopped at a ceiling or cancelled keeps all messages it received. A run with refused
actions keeps the refusal line and `agy`'s response, and an ordinary error keeps its diagnostic. An unsuccessful
run with tool steps adds up to nine recent steps from events the adapter has already read, one shortened line
each, newest last. A provider safety stop keeps its diagnostic alone. hansa saves the full report text the
adapter returns. Read it with `hansa show ID --report`.

The answer includes `error_diagnostic` with the failure diagnostic when it reports refused actions or appends
recent tool steps, and with an empty string when it answers at a ceiling or stop. When the report ends with a
`Recent tool steps` section, `report_tail_lines` counts its lines, including the heading.

## How failures read

A failed run is answered with the fields and sentences the Codex adapter gives for the same kind of failure, so
that hansa treats it the same way:

| what `agy` said | what hansa does |
|---|---|
| not signed in | rests the provider for a sign-in, naming the command above |
| a model it does not know | rests the provider until its model is changed or a check passes |
| a level the model has not, or one its name contradicts | fails the run alone: the effort may be one task's |
| quota used up | rests the provider until the quota resets, a time the adapter reads from `agy`'s quota command (`/usage`) |
| a spend cap or prepaid balance reached | rests the provider until it is topped up |
| blocked by content safety filters | stops the task for a person, as a safety stop |
| a dropped connection, a timeout, no capacity, a server error | queues the run again |
| a host `agy` needs refused by the sandbox | fails the run, naming the host and the lists that lack it |
| actions `agy` refused, at exit 0 | fails the run, naming what was refused |
| anything else | fails the run, in `agy`'s own words |

## The provider check

No model call, and no command of a model's. In a new empty folder and a sandbox of its own (the adapter's hosts
alone, the three writable folders of the workers' home, the folders a check may not read), the adapter runs
`agy`'s quota command and then `agy models`. The check fails when `agy` is not signed in, when the model's group
(`Gemini Models` for a `gemini-` id, `Claude and GPT models` for `claude-` and `gpt-`) has nothing left, or when
`agy models` does not list the model: its id, or a name without a level followed by the effort given, or by any
level. hansa's settings hold ids, not the display names `agy models` shows beside them.

## Not done yet

- **Going on in an earlier conversation.** A run that is cut off starts again from the beginning; `--resume` is
  refused.
- **Linux.** The tests pass there with fakes, but `agy` has not been run on Linux under srt.

## One sign-in folder serves one project

`agy` keeps every run's stored data in the workers' home, and a run's commands can read all of it. The adapter
deletes each run's conversation when the run ends, but whatever else `agy` keeps there is shared by every run on
that home. Give each project its own workers' home, signed in on its own.

## A refused start: a folder has become a link

The adapter refuses to start a run, or a check, when one of the folders a run may write in the workers' home
(`.gemini`, `.gemini/antigravity-cli`, `Library`, `Library/Application Support`,
`Library/Application Support/antigravity`, `Library/Caches`) is a symbolic link:
`<path> is a symbolic link; it must be a real folder (remove the link)`. srt would let a run write wherever the
link leads, and a run could have made it to open more to the next.

1. Look at where it leads: `ls -l <path>`. Treat what is there as written by a run.
2. Remove the link itself, not what it leads to: `rm <path>` (no `-r`, no `/` at the end).
3. The adapter makes the real folder at the next start. If the link was at `.gemini` or `.gemini/antigravity-cli`,
   `agy`'s sign-in went with it: sign in again with `HOME=<workers' home> <path of agy>`, then check the provider.

## Tests

`python3 -m unittest contrib.antigravity.tests` runs them alone; hansa's suite (`tests/run_parallel.py`) runs them
too. Fakes stand in for `agy`, srt and claude: no real `agy`, no network.
