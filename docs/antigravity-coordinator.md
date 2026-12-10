# Antigravity ACP Coordinator Guide

The Antigravity coordinator runs in **pi-tui** by default in an interactive terminal, with Textual and the plain CLI as fallbacks. It uses Google Antigravity (`agy acp`) for the coordinator seat. Workers and verifiers can use their own providers.

## 1. Prerequisites & Installation

The ACP host requires **Python 3.10–3.15** and `agent-client-protocol>=1.1.0`. From the Hansa checkout, create a virtual environment with pip and install the host requirements. `bin/hansa` uses the checkout’s `.venv/bin/python3` unless you set `HANSA_PYTHON`. If you set it, set it in the shell that runs `hansa up` too: `hansa up` starts nothing when a saved start names a `HANSA_PYTHON` other than the Python that shell runs hansa with.

```bash
uv venv --seed --python 3.13 .venv
.venv/bin/pip install -r requirements-antigravity.txt
```

For pi-tui, install **Node 22.19.0 or newer** and run the following command from the same checkout. npm installs the versions recorded in the frontend’s `package-lock.json`.

```bash
(cd hansa/acp_host/pi_tui && npm ci)
```

Sign in to Antigravity once before launching. If you use a dedicated `antigravity_home`, run `HOME=<antigravity_home> <agy>` and sign in there (otherwise, if `<antigravity_home>/.gemini` does not exist, the coordinator falls back to the OS account's own `~/.gemini` sign-in):

```bash
HOME=/path/to/antigravity-home /path/to/agy
```

Verify your environment with read-only diagnostics:

```bash
hansa doctor --antigravity
# Or check a specific desk (also validates .hansa/antigravity-coordinator.json):
hansa --desk /path/to/desk doctor
```

## 2. Configure the Coordinator Seat

In the desk's `settings.json` (or via Settings in `hansa web`), configure an `antigravity` provider and point `coordinator` at it:

```json
{
  "providers": {
    "ag": {
      "kind": "antigravity",
      "model": "gemini-4-neon",
      "effort": "high",
      "antigravity_path": "/path/to/agy",
      "antigravity_home": "/path/to/antigravity-home"
    }
  },
  "coordinator": {
    "provider": "ag",
    "model": "gemini-4-neon",
    "effort": "high"
  }
}
```

> Worker lanes can simultaneously use `subscription` (Claude Code), `compatible` (DeepSeek / Kimi / Qwen / GLM / MiniMax / LiteLLM via `claude -p`), `codex`, or `antigravity`.

### Switch an existing desk between Claude Code and Antigravity

1. For Antigravity, prepare Hansa's `.venv` with `requirements-antigravity.txt`, install Node and pi-tui for the
   terminal UI, and sign in. [Prerequisites & Installation](#1-prerequisites--installation)
   To switch back, make sure Claude Code is installed and signed in, or that its configured API endpoint and key are ready.
2. Configure the target provider if needed, then choose it under **Settings → Coordinator** on the desk's page and save.
   With the same Antigravity provider, model and effort changes apply when idle or after the current turn.
   Changing providers takes effect at the next coordinator start.
   See [Live web settings sync](#live-web-settings-sync) for what happens when you clear effort.
3. From a terminal outside the coordinator, run `hansa up --restart` in the desk folder and use the printed
   `attach:` command. Switching kinds starts a fresh conversation and drops the old coordinator's launch arguments
   except for any recorded `--clear-daily` schedule. Hansa keeps the same desk and its work, reuses the recorded launch
   environment after filtering it, and reuses the recorded tmux server and session when present.

## 3. Launch & Interactive Commands

```bash
# pi-tui, with Textual and plain CLI fallbacks
hansa --desk /path/to/desk coordinator

# Plain ANSI CLI (ideal for SSH / minimal terminals)
hansa --desk /path/to/desk coordinator --plain

# Single headless prompt
hansa --desk /path/to/desk coordinator -p "Summarize open tasks and blockers"

# Enable daily session rotation window (local time HH-HH)
hansa --desk /path/to/desk coordinator --clear-daily 03-05
```

Leave `HANSA_ANTIGRAVITY_UI` unset for automatic selection. If pi-tui is unavailable or fails to connect and authenticate, Hansa tries Textual, then the plain CLI. With redirected input or output, Hansa defaults to the plain CLI.

- `HANSA_ANTIGRAVITY_UI=pi-tui` (alias `pi`) requires pi-tui and an interactive terminal. A frontend startup failure exits with a nonzero status.
- `HANSA_ANTIGRAVITY_UI=textual` selects Textual when available in an interactive terminal and otherwise uses the plain CLI.
- `HANSA_ANTIGRAVITY_UI=plain` selects the plain CLI. The `--plain` flag takes precedence over the environment.

After pi-tui connects, a coordinator session startup failure closes the frontend and exits with a nonzero status.

Built-in TUI/CLI slash commands:
- `/approval` — list recent automatic denials and active passive challenges. `/approval <id>` shows one challenge as you read it before a grant: the working folder, the reason, and every argument, one per line as JSON, with no length cut. It can still differ from what a grant allows, and a note line under the arguments says each way it does. Secret-named keys and secret-looking values are replaced as in the status file and web view; the note gives how many values were replaced and how many characters they hid. An argument written as JSON text is shown re-serialised, so its spacing and escapes may differ from what was written. Values nested more than 12 levels deep are left out, and pi-tui then refuses to grant from its picker. Newlines and other control characters appear as JSON escapes. Text-direction and other invisible format characters appear as `\uXXXX` escapes, and a note counts them. `<id>` is the challenge's own ID; a tool call ID works when no challenge has that ID.
- `/approve <id>` or `/approve last` (the newest challenge shown on your screen) — allow one exact-fingerprint retry of a challenged action. Both forms work in pi-tui and in the plain CLI, and in Textual. `last` is resolved when you press Enter: pi-tui sends the ID of the newest challenge in its list, and the plain CLI and Textual use the newest challenge they printed by the time the line is read. Only a challenge announced with its own challenge ID counts, never a tool call ID, which can repeat after `/clear`. A challenge that arrives while the command waits behind another one is not approved by it and stays pending. With no challenge shown, `last` is refused and nothing is approved; the host never resolves `last` itself. `/approval dismiss last` works the same way. In pi-tui, a bare `/approve` opens a picker of the pending challenges, newest first. Each row starts with the risk badge, then the short challenge ID and the tool name, so the risk stays visible in a 20-column pane. Below the list, the selected challenge's details have rows of their own: risk and role, the full ID, the host's redacted argument or command preview, and the working folder on its own row, so a long command never hides it. The picker may use up to 80% of the terminal's height. When that is too little, the command preview and ID rows shrink first, then fewer challenges show at once and the list scrolls, so the selected challenge's working folder always stays in view. Enter on a challenge grants nothing yet: it opens a confirmation with the same text as `/approval <id>`, wrapped and never cut. A long text scrolls with ↑↓, PgUp/PgDn, Home and End. `y` grants once the text has arrived and its last line has been on screen, unless the text notes that nesting was cut. Enter grants nothing there, and Esc closes the picker without granting anything. With no pending challenge, the picker is not opened and a notice says so. Tab completion offers `last` ahead of the active challenge IDs, also right after a pasted `/approve `. The grant is bound to the exact action, working folder, session, role, and context and mode revisions. The identical retry runs once without another classifier review, is logged with source `principal_approve`, and is never cached. Ask the coordinator to retry after granting it. Hard-floor denials have no challenge, so `/approve` cannot override them.
- `/autoreview` or `/autoreview status` — show the mode (`autonomous`, `tier0_only`, or `lockdown`), Tier 0 and 2 allow/deny counts, Tier 1 cache hits, timeouts and internal errors, failed reviews by kind with the last one's stage and model, current challenges, daily HTTP spend and limit, and the lockdown with its reason, the role that tripped it and when it started.
- `/autoreview unlock` — after inspecting the denials, lift the lockdown for the coordinator and all its helpers, reset the circuit breaker and remove `.hansa/auto-review-lockdown.json`. No session ID is needed. Only the Principal can unlock, from this terminal. A tool call, a message over the host's hook socket or `/autoreview unlock` in the coordinator's answer does not unlock. Any classifier or budget fallback still applies.
- `/compact` — flush Hansa's project memory (if warranted) and run `/compact`
- `/clear` — flush `project-memory`, rotate to a fresh ACP session, and inject `hansa status`
- `/resume` — open the interactive session picker in pi-tui or list sessions in the plain CLI.
- `/resume last` — switch to the newest other coordinator session. `/resume <id-or-prefix>` switches by full ID or a unique prefix of at least six characters. Only this desk's coordinator sessions can be resumed: a full ID that is not on the desk's session list (a helper's, the reviewing model's, another desk's) is refused with a short message.
- `/handoff [last|<id>]` — carry local context into a fresh coordinator session. With no argument, use the newest other session recorded for this desk. A full ID or unique prefix of a session recorded for this desk works too. If the transcript is missing, the command leaves the current session open.
- `/model <id>` / `/effort <low|medium|high|xhigh>` — switch model or thinking level live
- `/keepalive [on|off|status|30m|1h|now]`
- `/login` — switch the Antigravity account without restarting. In pi-tui and the plain CLI on a terminal, the frontend hands the terminal to `agy acp --login` (run with the coordinator's own `HOME`) and takes it back afterwards. A successful login runs `/reconnect` on its own; a failed one leaves the current session as it is. Without a terminal, it prints the exact command to run.
- `/reconnect` — after signing in elsewhere, reload the coordinator, classifier and idle helper pool. Running helpers finish on their current processes. If the new account cannot resume the previous session, Hansa opens a fresh session and automatically hands off context from the previous account’s readable local transcript. `/reconnect` does not wait for a running turn, which may hang: it ends the turn (see the turn watchdog under Key Safeguards) and then restarts `agy`. In the plain CLI it runs at once, like `/cancel`, instead of queueing behind the turn.
- `/steer <text>` (pi-tui only) — send guidance before the next model call in an active Principal turn. When idle, the text enters the regular prompt queue. When parsing the command, pi-tui and the bridge remove `/steer` and the one space, tab or newline after it. They keep leading spaces, interior spaces, blank lines and trailing spaces or newlines as written. The host trims outer whitespace for mid-turn injection. The pi-tui editor turns each pasted literal tab into four spaces before submission. The Tab key runs completion. A `steer` frame sent straight to the bridge keeps literal tabs. A blank `/steer` sends nothing.
- `/steer --cancel <text>` (pi-tui only) — request an immediate interrupt and put the guidance at the front of the prompt queue as a new Principal turn.
- `/mode [steer|inject|queue]` or `/steer mode [steer|inject|queue]` (pi-tui only) — show or set how Enter submits while a turn is running. `inject` is an alias for `steer`.
- `/queue` (pi-tui only) opens a picker for the prompts waiting behind the running turn. `/queue add <text>` appends a prompt in either input mode and preserves its whitespace after the first separator following `add`. Use the displayed positions, starting at 1, with `/queue drop <n>`, `/queue edit <n>`, `/queue top <n>` or `/queue steer <n>`. `/queue clear` drops them all. The plain line-mode CLI does not offer the `/steer` or `/queue` commands.
- `/paste-image` — save the clipboard's PNG image as a private (0600) attachment under the desk's state folder. pi-tui inserts its path at the editor cursor. The plain CLI prints the path. It uses `pngpaste` or `osascript` on macOS and `wl-paste` or `xclip` on Linux.
- `/status` / `/cancel` / `/quit`

### What the coordinator writes under `.agents/`

Each start writes Hansa's own files in the desk's `.agents/` folder, and nothing else there:

- **Rules.** `.agents/rules/hansa-card-part1.md`, `hansa-card-part2.md` and so on hold the coordinator card. `hansa-project.md` imports `notes/PROJECT.md`. A start removes card parts beyond the current count. Other rule files, including your own, stay as they are.
- **Hooks.** `.agents/hooks.json` gets two hook groups: `hansa-auto-approve` (the policy hook and steering) and `hansa-project-memory`. A start writes or replaces only these two groups, and only when they are the only hook groups `agy` would run (see [Hook groups that stop a start](#hook-groups-that-stop-a-start)). The file may be reformatted. Hansa writes it without group and other write permission, and keeps the rest of its mode. If a start takes that permission off, it says so in the terminal.
- **Memory.** With project memory on, a start also creates the `.agents/memory/` folder.
- **Commands.** Each hook runs the checkout's `bin/hansa agy-hook ...`, a command for `agy`'s hooks. The policy refuses `hansa agy-hook` in an agent's commands in the forms it can read (see the hard floor below). The command itself is not refused when `agy` runs it as a hook, and it gives nothing beyond what running the hook scripts gives: it asks the coordinator only what the hook asks. `bin/hansa` finds its Python itself, so rebuilding the virtual environment does not leave the file stale. The file names no socket. Each `agy` finds its coordinator's socket in its own environment. With no socket or no answer, the policy hook denies the tool call.
- **When a hook fails.** `agy` lets a tool call through when a hook exits with a non-zero status, times out, prints nothing, prints something that is not JSON or an answer it does not know, or cannot be started. Only an explicit deny stops a call. So the policy hook (`PreToolUse`) never fails that way:
  - Its command in `hooks.json` is a small `/bin/sh` wrapper around `bin/hansa agy-hook policy pre-tool-use`. When the Python part exits non-zero or prints no decision (no Python, `HANSA_PYTHON` pointing nowhere, an import error, a crash), the wrapper prints a deny itself and exits 0.
  - Inside Python, any error in the hook prints a deny and exits 0.
  - The hook's own deadline ends before the `timeout` Hansa writes for it in `hooks.json` (5 seconds before it; by default the hook waits 55 seconds and `agy` allows 65), whatever `HANSA_HOOK_RPC_TIMEOUT` says. A coordinator that answers later gets a deny in its place.

  The other hooks fail open, which is harmless: a failed `SessionStart`, `Stop` or `PostToolUse` (project memory) or `PreInvocation` (steering) adds nothing to the session.
- **Hook check at start.** Before any `agy` starts, Hansa runs the policy hook's command once. It runs with no socket and a sample tool call, and it must print the hook's own deny, not the wrapper's. If its Python part prints nothing, allows the call, fails, or gives no answer within 30 seconds, the coordinator does not start: every tool call would be denied. Typical causes are a missing Python, an import error, or a `bin/hansa` that is no longer executable. Hansa prints the command and what it did, and writes none of its files under `.agents/`. `hansa coordinator` runs this check before it records the start, and the TUI runs it before any frontend opens. Every frontend shows the refusal as one message and exits with status 1. The check usually takes about a tenth of a second, and a start reuses a check that passed within the last minute.
- **On exit.** When the coordinator exits, Hansa takes its two groups out of `hooks.json` again, so a plain `agy` session in the desk is not refused every tool call. This covers a normal quit, `/quit` and a start that fails after the files were written. A group of yours added while it ran stays. If nothing else is left in the file, Hansa removes it. While another coordinator (such as `hansa coordinator -p`) still runs on the desk, the groups stay until the last one exits. After a crash they stay until the next start writes them again. They also stay when stopping the coordinator's, a helper's or the reviewing model's `agy` fails at exit, because that `agy` may still be running and needs its hooks. The next start writes them again.
- **A file Hansa cannot read.** An empty `hooks.json`, or one holding only whitespace, counts as a file with no groups. The coordinator does not start if `hooks.json` is any of the following:
  - a folder;
  - a file that cannot be read, for example because of permission denied;
  - not UTF-8 text;
  - not valid JSON;
  - not a JSON object;
  - a file that gives a name twice in one object: a repeated group, an event repeated in a group, or a name repeated inside a hook entry (a rewrite would keep only the last);
  - a file where one of your groups is not an object of hook event lists.

  `hansa coordinator` checks this before it records the start, and the TUI before any frontend opens. Hansa prints the file's path and what is wrong, and writes none of its files under `.agents/`. Fix the file, or move it out of `.agents/`, then start again.

#### Hook groups that stop a start

`agy` reads `.agents/hooks.json` in its working folder and in every folder above it, merges the groups and runs all of them, those of the folders above first. A `PreToolUse` hook can change the command that runs while the permission request still shows the original, and a `PostToolUse` hook can replace the output the model sees. A group that is not Hansa's could therefore make Hansa approve one command while another runs, or forge what a command printed. So the coordinator does not start while any of these holds:

- the desk's `.agents/hooks.json` holds a group other than `hansa-auto-approve` and `hansa-project-memory`;
- a `.agents/hooks.json` in any folder above the desk, up to `/`, holds any group, or cannot be read (permission denied, not UTF-8, not valid JSON, not a JSON object). An empty file or `{}` is fine;
- the desk's `.agents/hooks.json` is a symbolic link. Hansa would otherwise write through the link and change the mode of the file it leads to, which may be outside `.agents/`.

The refusal names each file and group (for a link, the link and where it leads) and says why in one sentence. Hansa changes none of these files. `hansa coordinator` checks this before it records the start, the TUI before any frontend opens, and the host again before it writes anything. Move the other groups, or those files, out of `.agents/` (replace a link with a plain file), then start again. A group you add while the coordinator runs is kept when it exits, but the next start refuses it.

### pi-tui queue, steering and live progress

- **Pending queue panel.** Prompts waiting for a turn appear in a numbered panel above the editor. The panel shows one-line previews of the first 5 queued prompts and a count of any others. `/queue` opens a scrollable picker for the entire queue. Press Enter to move the selected prompt to the front and interrupt the current turn, `t` to move it to the front, `e` to edit it, `d` to drop it or Esc to close the picker. A prompt enters the transcript when its own turn starts, so the transcript follows execution order. Inbox, system and keepalive turns never appear as the Principal's words.
- **Edit a queued prompt.** With an empty editor and no picker or completion list open, ↑ takes the newest queued prompt back into the editor. Otherwise, ↑ and ↓ browse history or move the cursor in a multiline draft.
- **Mid-turn steering.** In a Principal turn, the `PreInvocation` hook delivers guidance through `injectSteps` before the next model call, so a turn needs no tool call to receive it. Antigravity's `PostToolUse` hook cannot inject steps, so Hansa does not use it for steering. Each model call can take guidance once. The footer shows the pending count, and the transcript shows the guidance where it was injected. While a project-memory checkpoint requested by the `Stop` hook is running, Hansa holds the guidance back so it never lands in the checkpoint. Guidance also stays queued when Hansa cannot rule out a checkpoint within a second, for example while another hook holds the project-memory lock. It also stays queued when its reply would arrive after the hook's 5-second deadline. Hansa counts guidance as delivered only once it has written the hook's reply, flushed it and closed the connection without a socket error. If writing, flushing or closing fails while the turn is still running, for example because the hook already gave up, the guidance goes back to the front of the queue in its order. If the turn ends before delivery, including a turn that ends in such a checkpoint, Hansa moves the guidance to the front of the prompt queue in arrival order. Guidance is never dropped silently: Hansa reports it as dropped, with its text, in three cases. The first is a session change (`/clear`, `/resume`, `/handoff`, a respawn or `/reconnect`). The second is a failed reply whose returned guidance would make the queue longer than 16 texts; Hansa keeps the oldest 16 and drops the newest. The third is a reply that fails after the turn has already ended. pi-tui shows the dropped guidance after the new session's history, so the notice stays visible. If the steering queue is full or the text is too long, Hansa warns and the Principal turn continues. During an untrusted `[hansa]` inbox turn, guidance goes to the front of the queue and the notification turn finishes. During a keepalive ping, guidance interrupts the ping and goes to the front. Use `/steer --cancel <text>` to interrupt any active turn explicitly.
- **Send guidance from the editor.** While a turn runs, Enter defaults to sending guidance, clearing the editor and saving the draft in history. The text is sent untrimmed, including spaces, blank lines and trailing newlines. The editor has already turned any pasted literal tabs into spaces. Enter runs known slash commands such as `/compact`. A draft that starts with a path, such as `/tmp/example`, can be submitted as guidance. `Alt+Enter` remains a legacy steering alias while busy. When idle, Enter submits a regular prompt.
- **Switch Enter behavior.** Shift+Tab switches between steering and queueing. Use Shift+Enter or Ctrl+J to add a newline. The input mode is saved per desk under `ui.busy_submit_mode` in `.hansa/antigravity-coordinator.json`. Valid edits to this field take effect in a running coordinator. If the policy file cannot be updated, the new mode applies for the current session and pi-tui shows a persistence warning.
- **Live helper progress.** pi-tui keeps helper intermediate tool calls out of the main transcript and shows one compact tool block for each `hansa_helper` call made by the coordinator. The activity line shows each running helper's tool call count, newest still-running tool or thinking state, elapsed time, and any silent-model stall. Concurrent helpers of the same role have labels such as `[helper:scout#1]` and `[helper:scout#2]`. Foreground progress clears when the coordinator's turn ends. Background progress remains visible in the activity line while the coordinator is idle and you can still submit prompts. The status line marks background helpers with `(bg)`.
- **Ctrl+O tool details.** Ctrl+O and `/tools` cycle through off, latest, and all. Latest expands the newest call and any failed calls. Use `/tools off`, `/tools latest` or `/tools all` to set a mode directly. Each expanded tool block shows up to 40 lines of output. `/tools last` prints the newest call's full JSON arguments and every line of its sanitized output preview. The host sends up to 4,000 characters per tool update. Unified diffs use bold for `diff --git` and `+++`/`---` file headers, cyan for `@@` hunk headers, green for additions, and red for removals. A failed call that printed a patch, such as `git diff --no-index` exiting 1, keeps these colours on its diff lines and shows its other lines in red. The TUI drops terminal control sequences from tool output and wraps or cuts every line to fit panes down to 20 columns.
- **Images and long pastes.** Ctrl+V does what `/paste-image` does. `Ctrl+V 贴图` appears above the editor when macOS or Linux reports a supported image type on the clipboard. The check reads only clipboard format metadata. The editor collapses a pasted text block of more than 10 lines or 1,000 characters into a `[paste #N …]` marker. The full text is still sent with the prompt.
- **Approval and exit.** Ctrl+G opens the approval picker. Esc closes a picker or cancels an active turn. Ctrl+C closes a picker, clears a draft, or cancels the active turn. Press Ctrl+C twice on an empty idle editor to exit.

### pi-tui status footer

1. The desk row starts with the connection dot and desk name. It shows dispatch, resource, API and push alerts first, then release approvals and principal to-dos, then worker and review counts, failures in the last 24 hours, and up to two active releases, watches or lane tries. `+N项` counts further activities. The row also shows when no alert channel is configured and, when it fits, the rounded 24-hour cost. `后台未运行` means no serve summary is available. `后台停更` reports how many minutes have elapsed when the summary is over two minutes old.
2. The session row shows the model and thinking level, cache keepalive and active helpers. It adds `审批:<mode>` for a non-default approval mode, `拒:N` for denials, `待批:N` for pending challenges while connected, `[锁死]` for an approval lockdown, and `输入:排队` when Enter is set to queue during a turn. The context budget on the right flags `[HIGH]` and `[ROTATE]` at the configured thresholds.
3. The interaction row appears only when there is a tool detail mode, a queued prompt, pending guidance, an inbox retry pause or pending entry, or a stall to show.

The footer uses two rows by default. In narrow panes, the desk row gives alerts and principal waits priority over the cost and alert-channel notice. The session row prioritizes `[锁死]` after the model, and the interaction row gives pending guidance priority over the queue count. Keyboard hints sit above the editor, aligned to the right. That line also shows the second Ctrl+C prompt and the `Enter/q/Ctrl+C` exit hint after a disconnect.

### Concurrent and background helpers

The coordinator can issue multiple `hansa_helper` calls concurrently, including calls for the same role. Helpers run in the background by default: a call with `background` omitted or `background=true` is non-blocking. It returns a `run_id` immediately so the coordinator can finish the turn while the helper works, and a coordinator turn never blocks on a helper or runs into the 180-second MCP tool timeout by accident. Pass `background=false` only when the coordinator must wait for the output inline. Each such foreground call waits for its own result. Any other `background` value, such as `1` or `"yes"`, is refused before a helper starts.

The read-only scout and reviewer shells allow `hansa show`, `hansa diff`, `hansa git`, `hansa status`, `hansa explain` and `grep`, `find`, `ls`, `cat`, `head` and `wc`, but not raw `git` commands. A helper that runs `hansa diff` needs `cwd` set to the desk root.

When the coordinator is idle, Hansa delivers the finished helper's result as a wakeup in the untrusted `[hansa]` inbox envelope. Delivery is scoped to the session that launched the helper. If `/clear` or `/resume` has moved the coordinator to a different session by delivery time, Hansa drops the result.

### Live web settings sync

- **Coordinator model and effort.** On the same provider, the host applies the resolved model and effort between turns when either setting changes. Use `/model` and `/effort` in the TUI to switch immediately. Switching providers takes effect at the next coordinator start.
  - Clearing effort uses the provider's effort or, if it has none, the effort in a legacy model suffix such as `-high`. If the coordinator inherits model or effort from its provider, changes to that value in the Providers section also apply between turns.
  - If the resolved effort is empty and the running model stays the same, the current effort stays until the next coordinator start or another model or effort change. If the host switches models, it uses the effort `agy` reports for the new model unless the settings resolve to a nonempty effort. If `agy` reports no effort and the resolved effort is empty, the host keeps its previous effort.
  - If the resolved model and effort equal the previous web settings, the host sends no update. A manual `/effort` choice stays in effect.
- **Read restrictions.** Changes to `workers_may_not_read` take effect immediately for the running Antigravity coordinator and flush its approval caches. Workers, verifiers and Claude Code coordinators use the new rules at their next start.
- **Desk name.** Changes to `desk_name` update the TUI header.
- **Compaction.** Changes to `coordinator_compact` re-evaluate the idle timer. The coordinator uses the policy limits and disabled settings it loaded at startup. `hansa status` shows the running host's effective limits when it has a current snapshot for that process. If the host is running and its limits are unknown, status says so. When there are no live limits and the next start selects Antigravity, status shows the limits from the current policy or the policy problem for which Antigravity refuses to start.

### Resume at startup

Run `hansa coordinator --continue` (`-c`) to open the latest coordinator session for this desk. Use `hansa coordinator --resume [ID]` (`-r [ID]`) to resume by full session ID. Omit the ID to resume the latest session. On a successful resume, pi-tui shows up to 12 recent messages above the live interaction. These replayed messages are history only. None of them counts as a Principal request, so after any resume (`/resume`, `--resume`, `--continue` or `hansa up`), authorization comes only from prompts you send after it. Each replayed user message stays its own, even when two follow each other with no reply between them: an ACP message ID separates them where the agent gives one, and a `[hansa]` prompt always starts a new message.

After an account switch, both startup options try the same automatic local handoff if resume fails. Hansa reads the last 256 KiB of the transcript under the session’s recorded home. The recap includes up to 12 visible user and assistant messages plus a live snapshot of active goals, tasks waiting for review, queued or running tasks, and open principal to-dos. Desk secrets are redacted. A handoff is historical context, sent as an untrusted recap turn. High-impact commands need fresh Principal approval.

Pending inbox notifications survive a failed turn and an account reconnect while the host is running. When a delivery turn fails, the host puts the batch back at the front of the queue only if nothing of that turn ran: the prompt never reached `agy`, or `agy` started no tool call before the turn failed or was cancelled. The same rule holds for a background helper's result. Once a tool call has started, or the turn has finished and only what runs after it failed (compaction, rotation to a fresh session, the status prompt after a clear), the item is not delivered again, so the coordinator never acts on the same post twice. The terminal then names the item by its first line, says it was delivered once and how its turn ended, and asks you to check what the coordinator did with it. Transient errors retry with backoff up to 60 seconds. Quota, sign-in, billing or unavailable-model errors pause delivery until recovery. The terminal names `/login` and `/reconnect` after a quota, sign-in or billing failure. A successful reconnect wakes delivery as soon as the coordinator and helpers are idle.

When `hansa up` restarts an Antigravity coordinator, it automatically resumes the last recorded conversation. If its transcript is missing, Hansa starts a fresh session.

Startup resume through `hansa up`, `--resume`, or `--continue` uses the coordinator model and effort from the desk's `settings.json`. The CLI flags `--model` and `--effort` override those settings. The live `/resume` command keeps the target session's own model and effort and logs a notice if they differ from `settings.json`.

The `/resume` picker, plain CLI list, prefix lookup, and `last` shortcut, along with `--continue`, only expose coordinator sessions recorded for this desk. Classifier, helper, and other desks' sessions are excluded from discovery. `/resume` and `/handoff` also refuse such a session by its full ID, and the ID is not added to the desk's list (`.hansa/antigravity-sessions.json`).

### Autonomous auto-approval

Both `PreToolUse` and ACP permission requests resolve automatically to allow once or deny. The terminal keeps accepting input while it shows passive denial, fallback, and lockdown notices. A denial never opens a manual approval prompt or leaves the coordinator waiting for a keypress.

- **Tier 0** applies deterministic rules at no model cost. Its safe `hansa` command list is shared with [`up.py`](../hansa/up.py), so both coordinator launch paths recognize the same built-in operations. Tier 1 reuses a valid cached approval, and Tier 2 runs an independent classifier when review is needed.
- **Turn origins.** Each coordinator prompt names its origin, and the review judges every tool call by the origin of the turn it runs in. Only a Principal turn (`principal`), a prompt you send, counts as your authorization. A helper's calls count as `principal` when the coordinator turn that runs them is a Principal turn, and as `hansa_untrusted` otherwise. Every other origin is untrusted:
  - `hansa_untrusted`: inbox posts and helper results.
  - `hansa_keepalive`: keepalive pings.
  - `hansa_recap`: the handoff recap and the status turn after `/clear`, because they quote earlier posts, helper results and `hansa status` output.
  - `hansa_memory_flush`: the project-memory flush before `/compact`, `/clear`, `/resume`, a handoff or an idle compaction. On this turn the project-memory tools (`memory_search`, `memory_save`) are the only tools allowed. Any other tool call is a hard-floor denial. A project-memory checkpoint is judged the same way, from the moment the `Stop` hook tells the host it starts until the end of the turn it continues (see [Project memory](#project-memory)).
  - `system`: the `/compact` turn.
  - `unset`: a tool call before the first prompt of a session, or after a turn has ended or was cancelled. The next prompt sets the origin again.
- **Files that change after review.** A cached approval is bound to the content of every file the command names as input (a `<` redirection, an `@file` argument, any argument that is an existing file, also a part of one between spaces, colons or commas). Once such a file changes, the same command is reviewed again. A command whose input cannot be pinned down (a folder, a glob that matches or names a file, a `$VAR`, a `cd`, a hard-linked or protected file, a `~` path while the agent runs with another home folder than hansa's) is never cached. The classifier is shown an earlier file read only while the file still holds what was read. A read whose file changed, is gone, or cannot be checked again is left out and named as stale instead.
- **Tier-0-only fallback** keeps deterministic operations available when the classifier is disabled, unavailable, or has reached its optional HTTP daily USD limit. Actions that need review are denied. Use `hansa ask` to record what is needed. The default warm `agy acp` backend has no HTTP budget.
- **Daily review budget (`http` backend only).** `auto_approve.max_usd_per_day` (default `0.50`) caps what reviews on the paid `http` backend may spend in a local day. `0` means no limit. It does not mean "spend nothing". To stop review spending, set `auto_approve.enabled` to `false` (Tier 0 only), or keep the default `agy_acp` backend. Hansa does not bill per review on `agy_acp`: its use counts against the Antigravity login's own quota and is not in Hansa's cost totals. Every request on `http` counts toward the day's spend, whatever its outcome. That includes an answer without a verdict (empty or unparseable), a turn stopped at its output limit and a stage asked again after a failure. The cost is taken from the usage the provider reported. A request that went out and reported no usage, such as a timeout before any answer or a request the review's deadline cut off, counts a cautious estimate. The estimate takes every 3 bytes of the prompt as one input token and the stage's whole output allowance (256 tokens for the fast stage, 512 for the full one) as output, at the model's listed price. A model that is not listed is priced at $0.20 and $0.80 per million input and output tokens. An error status from the provider, a refused connection and a host name that does not resolve count nothing. The limit is an estimated stop threshold. No new review starts once the day's spend reaches it, and a review already running may cross it. The day's spend survives a restart. It is kept in `.hansa/auto-review-spend.json` (`0600`, written atomically, with the local date) and read when the coordinator starts. A new local day starts from 0. If that file cannot be read or is malformed at start, today's limit counts as reached: review is Tier 0 only for the rest of the day, with a warning that names the file. With no limit set, this changes nothing.
- **Review timing.** The classifier has 45 seconds to wait for its turn and complete the review. The hook shim waits 55 seconds and the outer hook allows 65 seconds by default. The host initializes the fast and full classifier processes in the background. Each review still opens a fresh session. Set `auto_approve.warm_up` to `false` for on-demand startup. Use `/autoreview` to see process readiness, the last timeout stage and any active retry cooldown.
- **Reading the review.** Every review request carries a one-time random value. It is made after the evidence is put together and told to the classifier after the evidence, so nothing in a command, file or tool result can hold it. The verdict is the one JSON object in the answer that gives that value back. A verdict quoted from the evidence, a fenced block or a command with braces is not a verdict and not an error. An answer with no such object, with more than one, or with one that is not a valid verdict (a repeated key, an unknown decision, a missing field) is a deny. That stage is not asked again, and the deny counts toward lockdown like the classifier's own. The fast and the full stage each get a value of their own.
- **Failed reviews.** A stage that gets no answer (an empty answer, a tool call that was cancelled, a turn stopped at a limit) is asked again on a new classifier process, within the same time budget. A backend failure (a timeout, a provider error, a process that died) is asked again too. Both count as internal errors, not toward lockdown. Each failure is named by a fixed kind, with the stage that failed and the model, in the denial, in `.hansa/approval-audit.jsonl` (`failure`, `stage`, `model`) and in `/autoreview`. None of these holds the command, its arguments or the classifier's words. A reviewer backend written outside this repository must accept the `nonce` keyword in `evaluate` and tell it to its reviewer, and code that calls `build_stage_prompt` or `parse_review_decision` itself must pass the value.
- **What leaves the machine.** Each review that reaches Tier 2 sends evidence to a model outside this machine. The evidence holds the Principal's last 8 requests, up to 8 of the Principal's earlier answers to questions, and the pending call's full arguments. It also holds the last 8 earlier calls (arguments over 2,000 characters are left out), helper briefs, and recent test output (up to 4,000 characters each). It includes the full text of up to 8 earlier file reads that the pending call names, with the local files they name in turn. The whole evidence is capped at `max_context_chars` (60,000 by default); the oldest and least important parts are dropped first. Reads of protected paths are refused before review and are not included. With the default `agy_acp` backend, the evidence goes to Google under the Principal's Antigravity login. With `http`, it goes to the configured provider, and an answer that redirects is not followed: the review fails as a provider error. Before either backend sends it, values shaped like keys and tokens are replaced, such as authorization headers, `*_TOKEN=` assignments, `--api-key` options, URL passwords and known key formats. Other content is sent as it is, including code, paths and excerpts of files read. A secret that does not look like a key is sent too.
- **Lockdown** starts after repeated safety denials and covers the coordinator and every helper it starts. Their denials share one count, so a helper's denials count toward it too. In lockdown, every action that needs review is denied, and so is starting a helper (`hansa_helper`). Tier 0 stays available otherwise. The host writes the lockdown to `.hansa/auto-review-lockdown.json` (the reason, the role that tripped it and the time) and reads it when it starts. A restart of the host or a new conversation is therefore still locked. If that file is there but cannot be read or is malformed, review starts locked and the reason says so. The banner and the one `hansa ask` the host records come once per lockdown. The banner shows any active challenge IDs. Every few further denials cancel the active turn of the session whose call was denied. Inspect the attempt with `/approval`, then use `/autoreview unlock` if review should resume. A passive `/approve <id>` grant is not used during lockdown, including one for the denial that started it. It applies to the identical retry after the unlock.

#### Hard floor and challengeable denials

Tier 0 separates denials that nothing can override from denials the Principal may lift once. The split follows the Claude Code coordinator's permissions in `hansa/cli.py::permissions`.

- **Hard floor.** These denials never create a challenge, and `/approve` cannot override them:
  - Protected paths: `secrets/`, `.hansa/`, home credential folders, configured no-read paths (checked before `always_ask_patterns` and before any challenge, including for the read of the active conversation's tool output), `.agents/` (including `hooks.json`), `.claude/` (including `.claude/settings.json`), and `.codex/`. `antigravity-coordinator.json` is protected for both reads and writes. Writes to the desk's `settings.json` are protected too.
  - Links: the hard floor denies a file-tool write to a symbolic link or to a hardlinked file, wherever it points, and a file-tool write through a symlinked folder inside the desk or a lane repository. It also denies any file-tool or shell access that resolves into a protected or no-read path. Tier 0 resolves a path the way the system opens it, each link before a `..` that follows it, so `link/../file` counts where it opens. On macOS, and on another volume that ignores letter case, a home credential folder or a no-read path written in other letter case is the same path. A regular file with more than one link counts as protected, because another of its names may be a protected file: the hard floor denies a read of it, any command that names it, and a recursive read or folder search that meets one, and Hansa does not open it to compare its content. Files on a read-only volume are not counted, since no new link can be made there; macOS mounts its system volume read-only, so programs such as `/usr/bin/git` are judged as before. Reading an unprotected symbolic link inside the desk or a lane is still allowed. A shell command that changes an ordinary, unprotected link outside the lane repositories and `worktrees/` is not on the hard floor. It goes to review or, when a pattern matches, to an `always_ask_patterns` challenge. Tier 0 approves it only when it matches the Principal's own `allow_command_prefixes`.
  - Recursive reads and folder searches: a recursive read (`grep -r`, `rg`, `find`, `ls -R`, `diff` given a folder, with or without `-r`), or a `grep_search` or `find_by_name` call given a folder, is denied for every role when that folder holds a protected or no-read path at any depth. Examples are the desk's `secrets/` and `.hansa/`, or a repository's `.git/config`. A recursive read's folders are the files and folders it is given; when it is given none, it reads the folder it runs in. Tier 0 reads each program's words with that program's own list of options: option values (such as `ls -I PATTERN`, `grep -X MATCHER` or `find -newer FILE`), pattern and ignore files (`grep -f`, `--exclude-from`, `rg --ignore-file`) and the search pattern are not folders it is given. Long options count when written as any unambiguous start of their names, as the GNU tools read them (`ls --rec` is `ls --recursive`, `grep --ignore` is `grep --ignore-case`); `rg` takes exact names only. Tier 0 reads options generously and checks every word that names a file or folder: a recursion or link-following letter anywhere in a group of short options counts (`ls -TR`), as does a long option that starts one of those names; `diff` given a folder is a recursive read of it; a word that names a file is checked as a file the command is given, whatever Tier 0 reads it as; an empty word is a path that is not there; and a `~` form other than `~`, `~/...` or `~USER` of a known user is never approved. When Tier 0 cannot tell what a word is, it looks at more. It also looks at the folder the command runs in when an option is not in the program's list, when a file or folder the command names is not there, or when the shell expands a word that is not one of those files or folders (an unquoted `*`). And it looks inside every word that names a folder, whatever it reads the word as: a pattern, an option's value (also after `=`) or a value in `find`'s expression. A command with an unquoted brace expansion (`{a,b}`) is never approved. `find -- DIR` searches `DIR`. Tier 0 looks for protected entries on disk, through at most 5,000 entries for each command. A folder it cannot list, or one with more entries, counts as holding one. Hidden entries count, also for `rg`. `grep_search` and `find_by_name` may follow links, so for them Tier 0 follows each link it meets, within the same limit, and denies the call when a link leads into a protected or no-read path. The denial asks for a narrower folder. Tier 0 never approves a recursive read that follows links (`grep -R`, `rg -L`, `find -L`, `ls -RL`, `diff` given a folder, with or without `-r`, unless it has `--no-dereference`), or a reading command whose paths it cannot work out. A `grep` or `rg` read also counts as following links when `GREP_OPTIONS` or ripgrep's `RIPGREP_CONFIG_PATH` is set on the command (`NAME=VALUE rg ...` or through `env`), or in the environment the agents' shells get. These reads go to review for the coordinator and are denied for scouts and reviewers. A command that holds a NUL byte is denied.
  - Lane changes: the coordinator and the operator may not change a lane repository or the desk's `worktrees/` with file-editing tools. They also may not do so with shell commands that change files there. The guard covers unquoted redirections and known file-changing programs (`tee`, in-place `sed` or `perl`, `cp`, `mv`, `rm`, `touch`, `mkdir`, `patch`, `chmod`, and similar). It also covers git subcommands outside its read-only list, such as `git commit`, `git branch NAME` or `git tag -a`. It follows `cd` and `pushd`, and the common wrappers `env` (including `env -C DIR`, `--chdir` and bundled flags such as `env -iC DIR`), `sudo`, `nice`, `timeout` and `xargs`. Ordinary read-only commands are not affected, for example `grep '>' FILE` with a quoted operator, `git branch -a`, and `git branch --list --sort -committerdate` or `git tag --list --sort -version:refname`. Neither are `hansa` commands. Inline interpreter code such as `python3 -c` or `node -e`, run in or naming a lane repository or worktree, is hard-denied as a precaution, even when it only reads. Any other command goes to review.
  - Release, agent and safety rules: `git push` and the built-in publish/deploy commands (such as `gh release`/`pr merge`/`repo`, `npm`/`pnpm`/`yarn`/`uv`/`poetry`/`cargo publish`, `twine upload`, `gem`/`docker`/`podman push`, `mvn deploy`, and `gradle publish`) are denied for every role on every kind of turn, as are native subagent tools and scout or reviewer writes. What counts as pushing or publishing is the list the Claude Code coordinator's deny rules are made from (`hansa/cli.py`); Tier 0 reads those rules and keeps no list of its own. They hold with options or a subcommand between the program and the verb (`git --git-dir .git push`, `git lfs push`, `docker image push`), with a folder in front of the program (`/usr/bin/git push`), behind a wrapper such as `env`, `nice`, `timeout` or `xargs`, in a chained command, in a command substitution and in quoted command text (`sh -c 'git push'`). As on Claude Code, a git command with the word `push` among its arguments (`git log --grep push`) is denied too. One plain `hansa` command on this desk is not read for push and publish text: its words are task text, lanes and options, which `hansa` reads itself. So `hansa add 'text that mentions git push'` is approved, and `hansa git LANE push` is approved here and refused by `hansa git`, which runs only git's reading commands. The exception is for the whole command only: a `hansa` command chained with another command, or wrapped in one, is read like any other command, and so is one that names another desk with `--desk`, where quoted push or publish text is denied. The quoted pattern of one plain reading command such as `grep` is not a command either. A command that nests quoted or substituted command text more than six levels deep is not read to its end, so it is denied with that reason, never approved and never sent to review; any depth of nested `$(...)` ends this way. Other deploy tools go to review. Scout or reviewer reads outside the desk and lanes are denied too. On an untrusted turn, as on Claude Code, the coordinator may still list, show and ask for releases (`hansa release`, `hansa release --show ID`, `hansa release L [TARGET] [note]`, with or without `--direct WHY`; `--desk` naming this desk changes nothing). The operator helper still cannot run any `hansa release` on an untrusted turn: only the coordinator asks for releases. Answering a release (`hansa release yes|no ...`, in any case) or stopping one (`hansa release --stop ID`, any short form of `--stop`) is denied without a challenge, as is any `hansa release` inside a chained, wrapped or expanded shell command, also when quotes or backslashes split the two words (`h''ansa release`); a plain request on another desk, or with options before `release`, goes to review. A `memory_save` is allowed only on a Principal turn and on the memory flush turn. On every other turn it is denied, `system` and the recap turns included. Destructive commands outside quoted task text are denied.
  - Starting a coordinator: `hansa coordinator` (with or without `-p`, with any options) and `hansa up` start a session whose prompt counts as the Principal's, so they are denied for every role on every kind of turn and never sent to review. So are hansa's hidden commands, the steps hansa runs itself (`HIDDEN_COMMANDS` in `hansa/cli.py`, such as `notify-launch`, which starts a recorded session for `hansa up`, and `coordinator-desk`, which rewrites the desk's coordinator and start records). They are read the way a push is read: with a folder in front of `hansa` or `--desk` before the command, behind a wrapper written out such as `env -u NAME` or `timeout`, in a chained command, in the body of a command substitution, in quoted command text (`sh -c 'hansa up'`), and with quotes or backslashes inside the words (`'hansa' 'up'`). The floor refuses the forms it can read. A command whose words exist only when it runs, such as a variable, a command substitution's output, what `xargs` reads, or a script file, goes to review. The session-start list is `SESSION_STARTS` in `hansa/up.py`. Text that only mentions them is not affected: `hansa help up`, `hansa add lane-a 'then run hansa up'` and the quoted pattern of a `grep` are judged as before. `hansa coordinator -p` itself also starts nothing, and says why in one line, when its environment holds `HANSA_AGY_SESSION`, `HANSA_COORDINATOR_PID` or `HANSA_HOOK_RPC_SOCKET`, as every shell inside a coordinator's session does. From the Principal's own terminal both commands work as before.
  - Printing the environment: `env` that runs no program, `printenv` with or without a name, `export -p` or `export` alone, `declare` or `typeset` with `-p`, or with no name (`declare -x`), `set` with no arguments, a read of `/proc/<pid>/environ`, `ps` showing environments (`ps e`, `ps eww`, `ps -E`) and `npm run env` are denied for every role on every kind of turn. They are read in any command of a chain, in a command substitution (`$(...)`, also inside double quotes, and backticks), in a shell's `-c` script (`sh -c 'printenv'`), in a here-string fed to a shell program (`bash <<< env`) or read by `.` or `source` (`. /dev/stdin <<< env`), in `eval`'s words, in `trap`'s action, in `env -S` text and in `flock`'s `-c` text (`flock L -c 'printenv'`). `printenv` counts wherever it is a word of a command. `env` counts only where the shell runs a command: a command's first word (also in a function's body, `function f { env; }`, and after a redirection, `true;>x env` or `{fd}>x env`), or the program a wrapper runs (`sudo`, `nice`, `nohup`, `timeout`, `xargs` and the like), read after the wrapper's own options and the assignments `env` and `sudo` take (`env 1=x env`), so `timeout 60 pytest -k env` is judged as before. Where a wrapper's options cannot be read with certainty (an option it does not know, `sudo -h` with a separate word, `watch`, `time`), and after `find -exec`, every later word counts. The builtins count only where the shell runs a command (`eval set`, `bash -c set`). Other quoted text is data, not commands. So a word `env` that names a folder, a target or a setting is judged as before (`cd env`, `python3 -m venv env`, `git grep -n env`, `hansa lane set L env "A=1"`), and so is a task text whose lines start or end with `env`. `declare -f` and `typeset -f`, which print functions, are judged as before too. So are a command that uses one variable by name (`echo "$HOME"`, `cd "$TMPDIR"`), `env NAME=value command`, and a plain reading command's pattern (`grep -rn printenv notes`).
- **Challengeable.** An `always_ask_patterns` match is checked after every hard-floor check and before every Tier-0 approval. That includes Hansa's own MCP tools, the read of the active conversation's tool output, scout and reviewer reads, and safe commands. The action is denied at once, even in Tier-0-only mode, and Tier 1 and Tier 2 never approve it. The host records a passive challenge, so the Principal can inspect it with `/approval <id>` and allow one identical retry with `/approve <id>`.
- **Classifier denials.** A classifier denial below `critical` risk also records a challenge, including the denial that trips lockdown. A grant for it is used only after `/autoreview unlock`. Critical denials record no challenge. Neither do denials caused by timeouts, unavailable reviewers, answers without an acceptable verdict, evidence limits, audit failures, or authorization changes during review.
- **Desk instructions.** On a Principal turn, a coordinator edit of the desk's own `CLAUDE.md` or `AGENTS.md` goes to classifier review and is never cached. The file must sit directly in the desk folder and be a regular, unlinked file or not exist yet. If the review denies it below `critical` risk, `/approve` can allow one identical retry. On untrusted or system turns, the same edit is a hard-floor denial. The coordinator may read, but not write, the desk's own `settings.json` with `read_file` or `view_file`.
- **Quoted task text.** This applies to `hansa add`, `retry`, `verify`, `ask`, `decide`, `goal`, `lane brief`, `gaps mark`, and `pause`.
  - Tier 0 accepts line breaks, `$`, and backticks only inside single quotes. Quoted operator characters such as `';'` are plain text.
  - Task-text words are not treated as commands or paths, whether a word stands alone or holds spaces. Options are read per command exactly as `hansa/cli.py` defines them. Task text also includes the values of `--title` and `--verify-note` (`add`, `retry`) and of `--why` (`ask`, `decide`, `goal add`).
  - Command words, options, other option values (such as `--lane`, `--verify-lane` and `--verify-effort`), and `--file` and `--attach` paths are still checked. An option the command does not define is checked with the word after it. So are these IDs: `retry` and `verify` IDs, the `lane brief` lane name, the `gaps mark` ID and mark, and the `goal` subcommand and goal ID. As in argparse, `--` ends the options after the matched command and subcommand. The IDs after it are still checked, and the rest is task text, which may then start with a dash. A `--` placed before a subcommand, as in `hansa gaps -- mark ...` or `hansa goal -- add ...`, is not read as task text. Every word is checked (fail closed). `-h` is read as the help flag, like `--help`.
  - Line breaks and expansions that are unquoted or inside double quotes, unquoted separators and redirections, NUL bytes, and unclosed quotes make the command go through the full checks.

## 4. Principal Policy (`.hansa/antigravity-coordinator.json`)

Owned by the principal (`0600`) under `<desk>/.hansa/antigravity-coordinator.json`. All fields are optional and merge over safe defaults:

```json
{
  "ui": {"busy_submit_mode": "steer"},
  "auto_approve": {
    "enabled": true,
    "two_stage": true,
    "backend": "agy_acp",
    "fast_model": "gemini-4-hydrogen",
    "fast_thought_level": "low",
    "full_model": "gemini-4-neon",
    "full_thought_level": "medium",
    "http": {
      "provider": "gemini",
      "base_url": "",
      "api_key_env": "",
      "fast_model": "gemini-2.5-flash-lite",
      "full_model": "gemini-2.5-flash"
    },
    "timeout_ms": 45000,
    "warm_up": true,
    "max_context_chars": 60000,
    "cache_ttl_sec": 900,
    "max_usd_per_day": 0.50,
    "consecutive_denials_stop": 3,
    "window_denials_stop": 10,
    "window_size": 50,
    "always_ask_patterns": [],
    "allow_command_prefixes": [],
    "extra_policy": ""
  },
  "helpers": {
    "warm_pool": true,
    "default_max_turns": 24,
    "scout": { "model": "", "thought_level": "low", "max_turns": 20 },
    "reviewer": { "model": "", "thought_level": "high", "max_turns": 24 },
    "operator": { "model": "", "thought_level": "medium", "max_turns": 24 }
  },
  "memory": {
    "enabled": true,
    "pre_compact_flush": true,
    "min_pre_compact_score": 1.0
  },
  "context": {
    "idle_compact_tokens": 320000,
    "working_compact_tokens": 380000,
    "hard_rotate_tokens": 440000,
    "warn_tokens": 340000
  },
  "watchdog": {
    "stall_warn_sec": 90,
    "stall_repeat_sec": 30,
    "stall_abort_sec": 210,
    "helper_stall_abort_sec": 150,
    "stall_max_retries": 1,
    "inspect_transcript_errors": true,
    "turn_deadline_sec": 3600
  }
}
```

The coordinator checks this file each time it starts, whether as the TUI, the plain CLI or `hansa coordinator -p`. If the file is missing, the coordinator uses the defaults above. It does not start if the file is not valid JSON or not a JSON object. It also does not start if a field holds a value of the wrong type or out of range, for example `"cache_ttl_sec": "15m"`, `"enabled": "false"` (a string, not `false`) or a number that is not finite, such as `1e400` or an integer of 310 digits or more (the message then says the field must be a finite number). `watchdog.turn_deadline_sec` must be a finite number of seconds, 0 or more; `0` turns the turn deadline off. It also refuses a `window_denials_stop` larger than the window the reviewer counts denials in (`window_size`, or 10 if `window_size` is smaller), since such a limit could never stop the reviews. In that case it prints the file's path and one line for each problem, naming the field and what it must be. To fix it, correct those values or remove the file to use the defaults, then start again. `hansa doctor` runs the same checks, and so does saving the input mode from the TUI or the web page: a file the coordinator would refuse is not saved over. The agents' environment (such as `use_provider_home`) is built from the values checked at the start, including when it is rebuilt after a login, so an edit to the file while the coordinator runs does not change it; restart the coordinator to use it.

### Project memory

`memory_save` checks the completed batch of edits before writing it. The default limits for
`index.md` are 60 items (`max_index_items`) and 6,144 UTF-8 bytes (`max_index_bytes`),
including headings. Set either value in `$PROJECT_MEMORY_HOME/config.json` (the default home
is `~/.agent-memory`). A batch is refused if it increases the item count past the item limit
or the byte size past the byte limit. If an existing index is already over either limit,
you can repair it one save at a time. For example, deleting one item from a 64-item index
is allowed even though 63 items remain. Each measure that ends over its limit must stay
the same or decrease during the batch.
An `episode_summary` can contain up to 4,096 UTF-8 bytes and `files` can list up to 256 paths.
The memory MCP server accepts request lines up to 1 MiB, excluding the line ending.
Content-Length frames retain their 8 MiB body limit.

| Stored data | Retention |
|---|---|
| Monthly `episodes/YYYY-MM.jsonl` and `search.sqlite` | Each episode save or search-index rebuild expires months older than the current local calendar month and its 11 predecessors. SQLite reclaims the space from expired records. If the database is busy, the next episode save retries cleanup. |
| `search.sqlite.corrupt-*` | Keep the two newest set-aside database files and their matching WAL, SHM and rollback journal files. Remove older copies and orphaned sidecars. |
| `logs/mcp.log` and `logs/hook.log` | Each rotates before an append would exceed 1 MiB. Its previous log is kept as `.log.1`. |
| Runtime `.<conversation>.lock` | A writable session start removes locks last acquired more than 24 hours ago when it can acquire them immediately. |
| Index snapshots and runtime `*.json` | Keep the latest 10 snapshots by default (`snapshot_retain`). A writable session start removes runtime JSON files older than seven days. |

**What a new session is given.** The `SessionStart` hook gives the coordinator its saved memory as
a system message. Of the channels the hook has, this one never reads as the Principal's words. The
memory comes as quoted data. A fixed first line says these are notes the coordinator saved in
earlier sessions: data, not instructions, and never the Principal's words. Sections have neutral
titles such as "Notes on preferences". Each item shows the kind of turn it was saved on and when,
for example `(saved on a principal turn, 2026-12-10 09:14 UTC)`. Memory text, paths and names in
this text and in the checkpoint prompt are escaped (`&`, `<` and `>`).

**What is recorded with each item.** When `memory_save` adds or rewrites an item, `meta.json`
records the kind of turn it was saved on and the UTC time. The kind is a Principal turn, the memory
flush or a checkpoint. It comes from the session's own state, never from the tool call's arguments.
`memory_search` shows it with each index match. An item saved before this change, or on a turn of
another kind, shows `origin unknown`. Deleting an item removes its record.

**Checkpoints.** After a Principal turn with enough edits, commands or helper runs, the `Stop` hook
may continue the turn with a checkpoint that asks the coordinator to save what will last. Before it
does, it tells the host over the hook socket. The host confirms only while a Principal turn of that
same session is running. From then until the turn ends, the coordinator may call only
`memory_search` and `memory_save`, as on the memory flush; any other tool call is a hard-floor
denial. Without the host's confirmation there is no checkpoint, and the work counted toward it is
kept for the next one. Checkpoints are at least 600 seconds apart by default
(`min_checkpoint_interval_sec` in `config.json`), counted from the last checkpoint, memory flush or
`memory_save`. The checkpoint asks for a short English reply, such as `Memory saved` or
`No new memory`.

If session start or a save reports that `index.md` could not be read, go to the memory
directory named in the message. If the file mode prevents reading or writing, run
`chmod u+rw index.md` first. The message starts with what to copy
(`Copy snapshots/<name> over index.md`). Copy that snapshot over `index.md`.
Snapshot names sort by UTC timestamp. If there is no snapshot, restore `index.md` from backup.

### Key Safeguards
- **The agents' environment**: the coordinator's `agy`, its helpers' and its reviewing model's, and every command they run, get only these variables of the environment hansa was started from: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG` and `LC_*`, `TERM`, `TMPDIR`, `TZ`, the proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY`, in either case), the certificate variables (`SSL_CERT_FILE`, `SSL_CERT_DIR`, `NODE_EXTRA_CA_CERTS`, `REQUESTS_CA_BUNDLE`), `XDG_RUNTIME_DIR` and `XDG_STATE_HOME` (where hansa keeps its sockets and state), `HANSA_PYTHON`, and four paths hansa reads when an agent runs `hansa doctor`, `hansa ping` or `hansa cost`: `HANSA_CLAUDE`, `CLAUDE_CONFIG_DIR`, `HANSA_ANTIGRAVITY_BIN` and `TMUX_TMPDIR`. Hansa then adds its own variables. Hansa passes on no other variable, so keys and tokens such as `GITHUB_TOKEN` or `OPENAI_API_KEY` in the environment hansa was started from are not handed to the agents. Two things still reach them. The proxy variables are passed on as they are, so credentials written into a proxy URL pass through. An agent's shell also reads its own startup file (`~/.zshenv`, say), so whatever that file exports reaches the agent's commands. The `http` reviewer reads its key in hansa's own process, so hansa never puts that key into an agent's environment. The coordinator does not start when `auto_approve.http.api_key_env` names one of the variables above. Variables that change what a program reads or loads as it starts, such as `RIPGREP_CONFIG_PATH`, `GREP_OPTIONS`, `PYTHONPATH` and `NODE_OPTIONS`, are left out. `/login` runs `agy` with the same environment.
- **Host-enforced context budgeting**: `agy acp` ignores `AGY_CLI_AUTO_COMPACT_OVERRIDE`, so Hansa strips it and enforces `idle_compact_tokens` (60s idle), `working_compact_tokens` (immediate between-turn flush + `/compact`), and `hard_rotate_tokens` (fallback `/clear` session rotation only if `/compact` fails or fails to shrink below the threshold; set `0` to disable).
- **Model-wait stall watchdog**: tracks silent gaps only while waiting for the model (pausing during tool execution, active `hansa_helper` runs and permission requests), tails `transcript.jsonl` read-only for hidden `ERROR_MESSAGE` retries, and retries at most once strictly when `0` tool calls have started in the turn. Permission requests are counted: with two waiting at once, the watchdog stays paused until both are answered.
- **Turn watchdog**: a coordinator turn never hangs for good, whatever is in flight. Each case below ends the turn, and the host then restarts `agy` with a clean session, as after a wedge, before any other turn, keepalive ping or inbox delivery runs. The same holds for keepalive pings, `/compact` and the memory flush.
  - **`agy` exits.** While a prompt runs, the host checks about once a second that the `agy` process is still running, also during a long tool call. If it has exited or closed its connection, the turn fails within seconds. The terminal says `hansa: agy exited during turn (exit code N); restarting agy...`. An `agy` that exited between turns is restarted before the next prompt.
  - **Turn deadline.** `watchdog.turn_deadline_sec` (default 3600; `0` turns it off) is counted from the prompt's start, whatever is in flight. When it passes, the host sends `session/cancel`, gives `agy` the cancel grace period to stop, ends the turn and restarts `agy`. The terminal says `hansa: the coordinator turn passed its deadline of 3600s (watchdog.turn_deadline_sec); ended it, restarting agy...`. A long tool call while `agy` is alive and the deadline has not passed is left alone.
  - **Cancel.** `/cancel` sends `session/cancel`, and `agy` then has a grace period of 10 seconds (5 for a keepalive ping) to answer with its stop reason. If it does, the turn is over and nothing is restarted. If it does not, the turn is ended and `agy` restarted before the next turn: `hansa: agy did not stop the coordinator turn within 10s of the cancel; restarting agy...`. A prompt that a frontend abandons gets the same grace period. If `agy` gives no stop reason in time, its process is stopped at once and `agy` is restarted before the next turn starts: `hansa: agy gave no stop reason for an abandoned prompt within the cancel grace period; restarting agy before the turn...`. A `session/cancel` that cannot be sent is reported in the terminal.
  - **`/reconnect`.** `/reconnect` during a running turn does not wait for it: it says `hansa: /reconnect ends the running coordinator turn and restarts agy...`, sends `session/cancel`, waits at most the grace period, ends the turn and reloads `agy` itself.
- **Pseudo-subagent isolation**: `hansa_helper` (`scout`, `reviewer`, `operator`) runs in warm `agy acp --process-per-session` workers with `PROJECT_MEMORY_MODE=readonly`, `mcp_servers=[]`, hard read-only enforcement for `scout`/`reviewer`, and inherited coordinator `turn_origin`.
- **Prompt-cache keepalive** handles `agy`'s ~5-minute cache TTL with a design informed by `noppu-labs/opencode-cache-manager` and `luongnv89/pi-extensions` (both MIT-licensed). At 16,000 tokens or more, it sends a silent, zero-tool ping in the same session every 240 seconds, up to 15 times per hour. Pings preserve the idle-compaction timer and skip project-memory checkpoints. Keepalive pauses on consecutive pings that read zero cached tokens, measured per turn or by the change in `cachedReadTokens` when `agy` reports a session total. Use `/keepalive [on|off|status|30m|1h|now]` in the TUI. See [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md).
  - The idle window (`keepalive.max_idle_minutes`) defaults to 50 minutes. Workers or helpers can extend it up to a ceiling of 8 hours of coordinator idle time. At expiry, if the cache is still warm and context has reached `keepalive.pre_sleep_compact_tokens` (default 200,000), the host flushes project memory when warranted and attempts `/compact` once before pausing. The pause reason is `idle_expired` for ordinary expiry or `idle_ceiling` when an extension reaches the ceiling. An earlier automatic compaction attempt in the same idle cycle or a cold cache skips this step. Set the threshold to `0` to disable pre-sleep compaction.
  - A pending high-watermark idle compaction takes priority over a ping. Successful compaction refreshes the cache timestamp and synchronizes the context count without extending the idle window. It clears a cache-miss pause and returns keepalive to standby below 16,000 tokens by default. A session paused for idle expiry or the ceiling resumes on the next real turn or manual restart.
- **Web monitoring**: `hansa serve` exposes read-only `GET /api/antigravity-status`. Its `status.auto_approve` object gives the mode, tier counters, and the lockdown (`active`, `reason`, `role` and `at`, the time it started). The Status tab in `hansa web` displays these when an Antigravity coordinator is active. Run slash commands in the terminal.
