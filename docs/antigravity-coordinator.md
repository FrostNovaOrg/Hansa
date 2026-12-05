# Antigravity ACP Coordinator Guide

Hansa supports running the **coordinator seat** on **Google Antigravity (`agy acp`)** while preserving full multi-model Worker/Verifier support (`claude -p` in `srt` for Claude & Anthropic-compatible open-source models, `contrib/codex`, and `contrib/antigravity`).

## 1. Prerequisites & Installation

Antigravity ACP coordinator requires **Python 3.10–3.15** (`agent-client-protocol>=1.1.0`; Claude-only desks remain zero-dependency). Create a `.venv` inside your Hansa checkout — `bin/hansa` automatically selects `$HERE/.venv/bin/python3` (or `$HANSA_PYTHON`):

```bash
uv venv --python 3.13 .venv
.venv/bin/pip install -r requirements-antigravity.txt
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

## 3. Launch & Interactive Commands

```bash
# Rich Textual TUI (falls back automatically to --plain when textual is absent or non-TTY)
hansa --desk /path/to/desk coordinator

# Plain ANSI CLI (ideal for SSH / minimal terminals)
hansa --desk /path/to/desk coordinator --plain

# Single headless prompt
hansa --desk /path/to/desk coordinator -p "Summarize open tasks and blockers"

# Enable daily session rotation window (local time HH-HH)
hansa --desk /path/to/desk coordinator --clear-daily 03-05
```

Built-in TUI/CLI slash commands:
- `/approval` — list passive one-time denial challenges
- `/approve <tool_call_id>` — grant one exact-fingerprint retry for a denied action
- `/compact` — flush vendored `project-memory` (if warranted) and run `/compact`
- `/clear` — flush `project-memory`, rotate to a fresh ACP session, and inject `hansa status`
- `/model <id>` / `/effort <low|medium|high|xhigh>` — switch model or thinking level live
- `/status` / `/cancel` / `/quit`

## 4. Principal Policy (`.hansa/antigravity-coordinator.json`)

Owned by the principal (`0600`) under `<desk>/.hansa/antigravity-coordinator.json`. All fields are optional and merge over safe defaults:

```json
{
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
    "timeout_ms": 15000,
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
    "inspect_transcript_errors": true
  }
}
```

### Key Safeguards
- **Host-enforced context budgeting**: `agy acp` ignores `AGY_CLI_AUTO_COMPACT_OVERRIDE`, so Hansa strips it and enforces `idle_compact_tokens` (60s idle), `working_compact_tokens` (immediate between-turn flush + `/compact`), and `hard_rotate_tokens` (fallback `/clear` session rotation only if `/compact` fails or fails to shrink below the threshold; set `0` to disable).
- **Model-wait stall watchdog**: tracks silent gaps only while waiting for the model (pausing during tool execution, active `hansa_helper` runs, and human permission prompts), tails `transcript.jsonl` read-only for hidden `ERROR_MESSAGE` retries, and retries at most once strictly when `0` tool calls have started in the turn.
- **Pseudo-subagent isolation**: `hansa_helper` (`scout`, `reviewer`, `operator`) runs in warm `agy acp --process-per-session` workers with `PROJECT_MEMORY_MODE=readonly`, `mcp_servers=[]`, hard read-only enforcement for `scout`/`reviewer`, and inherited coordinator `turn_origin`.
- **Prompt-cache keepalive (`hansa/acp_host/keepalive.py`)**: adapted from MIT keepalive patterns (`cache-warm` / `opencode-cache-manager`) for `agy`'s ~5-minute implicit cache TTL. Sends silent, zero-tool same-session pings every `240s` when `context_used >= 16k` (without resetting idle-compaction timers or triggering `project-memory` checkpoints), extends automatically while Hansa workers/helpers are running, stops after `max_idle_minutes` (default `30m`), caps at `15 pings/hr`, and auto-pauses on consecutive cache misses (`cachedReadTokens == 0`). Control live in the TUI with `/keepalive [on|off|status|30m|1h|now]`.
- **Lean Web monitoring**: `hansa serve` exposes read-only `GET /api/antigravity-status` and the web UI (`hansa web`) renders a compact status card on the Status tab when an Antigravity coordinator is active (interactive chat stays in the terminal TUI).
