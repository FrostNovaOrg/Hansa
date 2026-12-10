#!/usr/bin/env node
/**
 * Hansa Antigravity ACP Coordinator Frontend built on `@earendil-works/pi-tui` (MIT).
 *
 * Uses native main-screen differential rendering (`TuiMainScreen`) with hardware cursor
 * positioning so tmux scrollback, mouse selection/copy, and CJK IME candidate windows all
 * behave natively. Communicates with Python `AntigravityCoordinatorHost` via NDJSON over a
 * private 0600 AF_UNIX socket. The host hands this process alone a per-launch token through a 0600
 * `--token-file` (read and unlinked at once); the first frame on the socket must authenticate with it.
 */
import fs from "node:fs";
import net from "node:net";
import process from "node:process";
import {
  CombinedAutocompleteProvider,
  Container,
  Editor,
  Loader,
  Markdown,
  ProcessTerminal,
  SelectList,
  Spacer,
  Text,
  TuiMainScreen,
  matchesKey,
  truncateToWidth,
  visibleWidth,
  wrapTextWithAnsi,
} from "@earendil-works/pi-tui";

// ── ANSI theme helpers (readable on both dark and light terminals) ──────────
const RESET = "\x1b[0m";
const sgr = (code) => (s) => (s ? `\x1b[${code}m${s}${RESET}` : "");

const cBold = sgr("1");
const cDim = sgr("2");
const cItalic = sgr("3");
const cUnderline = sgr("4");
const cStrike = sgr("9");
const cRed = sgr("31");
const cGreen = sgr("32");
const cYellow = sgr("33");
const cBlue = sgr("34");
const cMagenta = sgr("35");
const cCyan = sgr("36");
const cGray = sgr("90");
const cBoldCyan = sgr("1;36");
const cBoldYellow = sgr("1;33");
const cBoldRed = sgr("1;31");
const cBoldMagenta = sgr("1;35");
const cBoldBlue = sgr("1;34");

const SELECT_LIST_THEME = {
  selectedPrefix: (t) => cBoldCyan(t),
  selectedText: (t) => cBoldCyan(t),
  description: (t) => cDim(t),
  scrollInfo: (t) => cGray(t),
  noMatch: (t) => cDim(t),
};

const EDITOR_THEME = {
  borderColor: (t) => cGray(t),
  selectList: SELECT_LIST_THEME,
};

const MARKDOWN_THEME = {
  heading: (t) => cBoldCyan(t),
  link: (t) => cUnderline(cCyan(t)),
  linkUrl: (t) => cGray(t),
  code: (t) => cYellow(t),
  codeBlock: (t) => t,
  codeBlockBorder: (t) => cGray(t),
  quote: (t) => cItalic(cDim(t)),
  quoteBorder: (t) => cGray(t),
  hr: (t) => cGray(t),
  listBullet: (t) => cCyan(t),
  bold: (t) => cBold(t),
  italic: (t) => cItalic(t),
  strikethrough: (t) => cStrike(t),
  underline: (t) => cUnderline(t),
  codeBlockIndent: "  ",
};

const RESUME_LOADING_MESSAGE = "正在获取历史会话…";

// turn_end error kinds that switching accounts (/login, /reconnect) can fix
const AUTH_ERROR_WHAT = {
  rate_limit: "额度或速率已用尽",
  authentication_failed: "登录已失效",
  billing_error: "计费出现问题",
};

function authErrorNotice(kind) {
  const what = AUTH_ERROR_WHAT[kind];
  if (!what) return "";
  return `当前 Antigravity 账号${what}（${kind}）。请直接在本终端输入 /login 切换账号（登录成功后自动重连）；`
    + "若已在其他终端完成 agy 登录，输入 /reconnect。待投递的收件箱通知均已保留，重连后会自动投递。";
}

// ── CLI arg parsing ─────────────────────────────────────────────────────────
function parseArgs(argv) {
  let socketPath = "";
  let tokenFile = "";
  for (let i = 2; i < argv.length; i++) {
    if (argv[i] === "--socket" && i + 1 < argv.length) {
      socketPath = argv[++i];
    } else if (argv[i] === "--token-file" && i + 1 < argv.length) {
      tokenFile = argv[++i];
    }
  }
  if (!socketPath || !tokenFile) {
    process.stderr.write("hansa-pi-tui: usage: main.mjs --socket PATH --token-file PATH\n");
    process.exit(2);
  }
  return { socketPath, tokenFile };
}

// F-01: read the per-launch bridge token and unlink its file straight away, whether or not the read worked.
function readTokenFile(tokenFile) {
  let token = "";
  try {
    token = String(fs.readFileSync(tokenFile, "utf8") || "").trim();
  } finally {
    try {
      fs.unlinkSync(tokenFile);
    } catch {
      // already gone
    }
  }
  if (!token) throw new Error("empty bridge token");
  return token;
}

// A06: tool blocks are keyed by session and call id, so a reused id after /clear or /resume never collides.
function toolBlockKey(msg) {
  const tcId = String(msg?.tool_call_id || "");
  if (!tcId) return "";
  return `${String(msg?.session_id || "")}\u0000${tcId}`;
}

// A14: no rendered line may be wider than the width it was rendered for (narrow panes included).
function clampLines(lines, width) {
  const w = Math.max(0, Math.floor(Number(width) || 0));
  return lines.map((line) => (visibleWidth(line) > w ? truncateToWidth(line, w, "") : line));
}

function fmtTokens(n) {
  const num = Number(n || 0);
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}k`;
  return String(num);
}

function fmtElapsed(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function formatSessionTimestamp(session) {
  const updated = Date.parse(session.updated_at || "");
  const recorded = session.at ? session.at * 1000 : NaN;
  const date = new Date(Number.isFinite(updated) ? updated : recorded);
  if (!Number.isFinite(date.getTime())) return "";
  return date.toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
}

function oneLine(str, maxLen = 140) {
  const clean = sanitizeTerminalText(str || "").replace(/\s+/g, " ").trim();
  if (clean.length <= maxLen) return clean;
  return clean.slice(0, maxLen - 1) + "…";
}

// Terminal escape sequences, removed whole: CSI (ESC [ or its 8-bit form), the string commands OSC, DCS, SOS, PM and
// APC up to their terminator (BEL or ST), and every other ESC sequence. An unterminated string command loses only its
// introducer; the controls left are removed one by one (cleanHostText).
// eslint-disable-next-line no-control-regex
const TERMINAL_ESCAPE_SEQUENCE = /(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)|\x1b[ -/]*[0-~]/g;
// What a terminal would not draw as text: controls, format characters (text-direction marks, embeddings, overrides and
// isolates; zero-width spaces; the byte-order mark ...), lone surrogates and line or paragraph separators. Kept: newline
// and tab, U+200D (the joiner inside emoji sequences) and a subdivision flag's tag sequence (group 1).
const TERMINAL_HIDDEN_CHAR = /(\u{1F3F4}[\u{E0030}-\u{E0039}\u{E0061}-\u{E007A}]{1,7}\u{E007F})|[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/gu;

// Text from the host (inbox posts, worker reports, notices, tool names, the coordinator's own words) as plain text:
// escape sequences and the characters above removed, line endings made newlines, so nothing it holds can move the
// cursor, clear or restyle the screen, write the clipboard or reverse how a line reads.
function cleanHostText(str) {
  return String(str ?? "")
    .replace(/\r\n?/g, "\n")
    .replace(TERMINAL_ESCAPE_SEQUENCE, "")
    .replace(TERMINAL_HIDDEN_CHAR, (ch, flag) => flag ?? (ch === "\n" || ch === "\t" || ch === "\u200d" ? ch : ""));
}

// Every string in a host message cleaned (cleanHostText), keys included; built with Object.fromEntries, so a
// "__proto__" key stays an ordinary property.
function cleanHostValue(value) {
  if (typeof value === "string") return cleanHostText(value);
  if (Array.isArray(value)) return value.map(cleanHostValue);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [cleanHostText(k), cleanHostValue(v)]));
  }
  return value;
}

// A message from the host with every string cleaned, once, before anything draws it. The one exception is the text
// of the approval confirmation: it shows such characters as visible escapes (sanitizeApprovalText), never removes them.
function cleanHostMessage(msg) {
  const clean = cleanHostValue(msg);
  if (clean.type === "approval_detail" && Object.hasOwn(msg, "text")) clean.text = msg.text;
  return clean;
}

// Tool output and queued text are shown as plain text (cleanHostText); tabs become spaces.
function sanitizeTerminalText(str) {
  return cleanHostText(str).replace(/\t/g, "    ");
}

// The approval confirmation shows the host's text as it is, with what a terminal would not draw as text shown as a
// visible \uXXXX escape (\UXXXXXXXX beyond the BMP), as the host does: controls (newlines aside), format characters
// (text-direction marks, embeddings, overrides and isolates; zero-width characters), lone surrogates and line or
// paragraph separators. The host escaped them already; this is the second line of defence, and it never removes one,
// so two values that differ only by such characters never look the same.
function sanitizeApprovalText(str) {
  return String(str ?? "").replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/gu, (ch) => {
    if (ch === "\n") return ch;
    const cp = ch.codePointAt(0);
    return cp > 0xffff ? `\\U${cp.toString(16).padStart(8, "0")}` : `\\u${cp.toString(16).padStart(4, "0")}`;
  });
}

// The host's note line saying some argument values were nested too deep to show (tui.py NESTING_NOTE): the
// confirmation refuses its grant key while the text carries it.
const APPROVAL_NESTING_NOTE = /^ {2}note: nesting cut:/m;

// the challenge the frontend shows as the newest: the latest created_at (when every one has it), else the last listed.
// Only a challenge with its own challenge ID counts: a tool call ID can come back after /clear.
function newestChallenge(challenges) {
  const list = (Array.isArray(challenges) ? challenges : [])
    .filter((c) => c && typeof c.challenge === "string" && c.challenge);
  if (list.length === 0) return null;
  if (list.every((c) => c.created_at != null && Number.isFinite(Number(c.created_at)))) {
    return list.reduce((best, c) => (Number(c.created_at) >= Number(best.created_at) ? c : best));
  }
  return list.at(-1);
}

// a key by pi-tui's name, or by one of the terminal's own byte sequences for it
function keyIs(data, name, ...raw) {
  if (raw.includes(data)) return true;
  try {
    return Boolean(matchesKey(data, name));
  } catch {
    return false;
  }
}

// Unified-diff output (git diff, apply_patch results) gets light colouring in the expanded tool view.
function looksLikeDiff(text) {
  const s = String(text || "");
  return /^(diff --git |@@ )/m.test(s) || (/^--- /m.test(s) && /^\+\+\+ /m.test(s));
}

// the colour of a unified-diff line, or null for a line that is not one ("index ...", context, other output)
function diffLineColor(rawLine) {
  const line = String(rawLine || "");
  if (line.startsWith("diff --git")) return cBold;
  if (line.startsWith("@@")) return cCyan;
  if (line.startsWith("+++") || line.startsWith("---")) return cBold;
  if (line.startsWith("+")) return cGreen;
  if (line.startsWith("-")) return cRed;
  return null;
}

function diffColorFn(rawLine) {
  return diffLineColor(rawLine) || cDim;
}

const TOOL_OUTPUT_LINES_EXPANDED = 40;
const QUEUE_PANEL_MAX_ROWS = 5;
const QUEUE_PANEL_HINT = "/queue 选择 · 空输入框 ↑ 撤回编辑 · /queue clear 清空";
const TERMINAL_TOOL_STATUSES = ["completed", "failed", "error", "cancelled", "canceled"];
const TOOL_DETAIL_MODES = ["off", "latest", "all"];
const STEER_COMMAND = /^\s*\/steer(?:\s|$)/i;
const QUEUE_ADD_COMMAND = /^\s*\/queue\s+add(?:\r?\n|[ \t]|$)/i;

// commands handled in this frontend alone (aliases not offered in the completion list)
const FRONTEND_ONLY_COMMANDS = ["exit"];

// "/steer <text>": everything after the command and its one separator (space, tab or newline), as written
function steerArgument(line) {
  return String(line || "").replace(/^\s*\/steer(?:\r?\n|[ \t])?/i, "");
}

function currentBusySubmitMode(state) {
  return (state.busySubmitMode ?? state.snapshot?.busy_submit_mode) === "queue" ? "queue" : "steer";
}

// A Tab in the editor forces path completion, which skips a command's argument completions. A pasted "/approve "
// never went through the typed-character trigger, so Tab is the only way to its completions: offer them first.
class ArgumentAwareAutocompleteProvider extends CombinedAutocompleteProvider {
  constructor(commands, basePath) {
    super(commands, basePath);
    this.slashCommandList = commands;
  }
  // "/approve " with the cursor in the arguments of a command that has argument completions: [command, args]
  argumentContext(lines, cursorLine, cursorCol) {
    if (cursorLine !== 0) return null;
    const before = String(lines?.[0] || "").slice(0, cursorCol).trimStart();
    const m = /^\/(\S+) ([\s\S]*)$/.exec(before);
    const command = m && this.slashCommandList.find((c) => c.name === m[1]);
    return command && typeof command.getArgumentCompletions === "function" ? [command, m[2]] : null;
  }
  // the parent says no to Tab on "/approve " (trimmed, it looks like a command name still being typed)
  shouldTriggerFileCompletion(lines, cursorLine, cursorCol) {
    if (this.argumentContext(lines, cursorLine, cursorCol)) return true;
    return typeof super.shouldTriggerFileCompletion === "function"
      ? super.shouldTriggerFileCompletion(lines, cursorLine, cursorCol) : true;
  }
  async getSuggestions(lines, cursorLine, cursorCol, options = {}) {
    const ctx = options.force ? this.argumentContext(lines, cursorLine, cursorCol) : null;
    if (ctx) {
      const [command, args] = ctx;
      const items = await command.getArgumentCompletions(args);
      if (Array.isArray(items) && items.length > 0) return { items, prefix: args };
    }
    return super.getSuggestions(lines, cursorLine, cursorCol, options);
  }
}

function isHelperRole(role) {
  return String(role || "").startsWith("helper:");
}

function helperRole(role) {
  return role ? (isHelperRole(role) ? role : `helper:${role}`) : "";
}

function helperRunKey(msg) {
  return String(msg.run_id || msg.session_id || helperRole(msg.role));
}

// the coordinator's own call that runs a helper (hansa_helper, possibly MCP-prefixed); args.role names the helper
function helperToolRole(block) {
  if (!block || block.role !== "coordinator") return null;
  if (!/hansa_helper/i.test(`${block.name} ${block.title}`)) return null;
  const role = String(block.args?.role || "").trim().toLowerCase();
  return role ? `helper:${role}` : "";
}

// "[helper:scout] step 4 · batch_search · 18s"
// the newest of a helper's tool calls still running ("" when none is)
function activeHelperTool(run) {
  if (run?.tools instanceof Map && run.tools.size > 0) return String([...run.tools.values()].at(-1) || "");
  return String(run?.tool || "");
}

function formatHelperProgress(run, now = Date.now(), discriminator = "") {
  if (!run) return "";
  const parts = [`[${run.role}${discriminator}] step ${run.steps}`];
  const tool = activeHelperTool(run);
  if (tool) parts.push(oneLine(tool, 40));
  else if (run.thinking) parts.push("思考中");
  if (run.stallSec > 0) parts.push(`静默 ${Math.round(run.stallSec)}s`);
  const sec = Math.max(0, Math.floor((now - run.startedAt) / 1000));
  parts.push(`${sec}s`);
  return parts.join(" · ");
}

function challengeRiskBadge(risk) {
  const r = String(risk || "unknown");
  if (/high|critical|danger/i.test(r)) return cBoldRed(`[${r}]`);
  if (/medium|moderate/i.test(r)) return cBoldYellow(`[${r}]`);
  return cGray(`[${r}]`);
}

function formatArgsPreview(args) {
  if (!args || typeof args !== "object" || Object.keys(args).length === 0) return "";
  if (typeof args.command === "string") return oneLine(args.command, 140);
  if (typeof args.CommandLine === "string") return oneLine(args.CommandLine, 140);
  if (typeof args.path === "string") return oneLine(args.path, 120);
  if (typeof args.Path === "string") return oneLine(args.Path, 120);
  if (typeof args.query === "string") return oneLine(args.query, 120);
  if (typeof args._preview === "string") return oneLine(args._preview, 140);
  try {
    return oneLine(JSON.stringify(args), 140);
  } catch {
    return "";
  }
}

// ── Custom pi-tui components ────────────────────────────────────────────────

class RuleLine {
  constructor(colorFn = cGray) {
    this.colorFn = colorFn;
  }
  invalidate() {}
  render(width) {
    return [this.colorFn("─".repeat(Math.max(0, Math.floor(width))))];
  }
}

class HeaderBanner {
  constructor(state) {
    this.state = state;
  }
  invalidate() {}
  render(width) {
    const deskName = this.state.deskName || "Hansa Desk";
    const snap = this.state.snapshot || {};
    const modelStr = snap.model
      ? `${snap.model}${snap.thought_level ? ` (${snap.thought_level})` : ""}`
      : "连接中…";
    const lanesText = (this.state.lanes || [])
      .map((l) => `${l.name}: ${(l.providers || []).join(" > ") || "—"}`)
      .join(" · ");

    const lines = [];
    lines.push(
      truncateToWidth(
        ` ${cBoldCyan("◆ Hansa Coordinator")} ${cGray("·")} ${cBold(deskName)} ${cGray("·")} ${cCyan(modelStr)}`,
        width,
      ),
    );
    if (this.state.deskRoot) {
      const meta = lanesText
        ? `   ${cGray(this.state.deskRoot)}  ${cGray("|")}  ${cDim("lanes:")} ${lanesText}`
        : `   ${cGray(this.state.deskRoot)}`;
      lines.push(truncateToWidth(meta, width));
    }
    lines.push(
      truncateToWidth(
        `   ${cGray("Enter 发送 · Shift+Tab 切换引导/排队 · Shift+Enter / Ctrl+J 换行 · ↑↓ 历史 · Ctrl+G 批准 · Esc 取消")}`,
        width,
      ),
    );
    lines.push(cGray("─".repeat(Math.max(0, Math.floor(width)))));
    return clampLines(lines, width);
  }
}

class UserMessageBlock {
  constructor(text) {
    this.text = String(text || "");
    this._cache = null;
    this._cacheW = 0;
  }
  invalidate() {
    this._cache = null;
  }
  render(width) {
    if (this._cache && this._cacheW === width) return this._cache;
    const innerW = Math.max(2, width - 4);
    const wrapped = wrapTextWithAnsi(this.text, innerW);
    const out = [""];
    wrapped.forEach((line, idx) => {
      const prefix = idx === 0 ? cBoldCyan("❯ ") : "  ";
      out.push(` ${prefix}${cBold(line)}`);
    });
    this._cache = clampLines(out, width);
    this._cacheW = width;
    return this._cache;
  }
}

class InboxMessageBlock {
  constructor(text) {
    this.text = String(text || "").trim();
    this._cache = null;
    this._cacheW = 0;
  }
  invalidate() {
    this._cache = null;
  }
  render(width) {
    if (this._cache && this._cacheW === width) return this._cache;
    const innerW = Math.max(2, width - 5);
    const out = ["", truncateToWidth(` ${cBoldYellow("⚡ hansa inbox")} ${cGray("(后台自动唤醒)")}`, width)];
    for (const rawLine of this.text.split("\n")) {
      const wrapped = wrapTextWithAnsi(rawLine, innerW);
      for (const w of wrapped) {
        out.push(` ${cYellow("│")} ${cDim(w)}`);
      }
    }
    this._cache = clampLines(out, width);
    this._cacheW = width;
    return this._cache;
  }
}

class ToolCallBlock {
  constructor(ev, isExpandedFn) {
    this.toolCallId = String(ev.tool_call_id || "");
    this.role = String(ev.role || "coordinator");
    this.name = String(ev.name || ev.title || "tool");
    this.title = String(ev.title || this.name);
    this.args = ev.args && typeof ev.args === "object" ? ev.args : {};
    this.status = String(ev.status || "in_progress");
    this.outputPreview = "";
    this.startedAt = Date.now();
    this.endedAt = null;
    this.isExpandedFn = isExpandedFn;
    this._cache = null;
    this._cacheW = 0;
    this._cacheExpanded = false;
  }
  update(ev) {
    if (ev.status) this.status = String(ev.status);
    if (ev.title && ev.title !== this.name) this.title = String(ev.title);
    if (ev.output_preview) this.outputPreview = String(ev.output_preview);
    if (TERMINAL_TOOL_STATUSES.includes(this.status) && this.endedAt === null) {
      this.endedAt = Date.now();
    }
    this.invalidate();
  }
  invalidate() {
    this._cache = null;
  }
  get failed() {
    return this.status === "failed" || this.status === "error";
  }
  formatArgs() {
    try {
      return JSON.stringify(this.args, null, 2);
    } catch {
      return String(this.args);
    }
  }
  render(width) {
    const expanded = Boolean(this.isExpandedFn(this));
    if (this._cache && this._cacheW === width && this._cacheExpanded === expanded) {
      return this._cache;
    }
    const isHelper = this.role !== "coordinator";
    const failed = this.failed;
    let icon;
    if (this.status === "completed") icon = cGreen("✓");
    else if (failed) icon = cRed("✗");
    else if (this.status === "cancelled" || this.status === "canceled") icon = cYellow("⊘");
    else icon = cCyan("⟳");

    const roleTag = isHelper ? `${cMagenta(`[${this.role}]`)} ` : "";
    const argHint =
      this.title && this.title !== this.name ? oneLine(this.title, 120) : formatArgsPreview(this.args);
    const dur = this.endedAt !== null ? ` ${cGray(fmtElapsed(this.endedAt - this.startedAt))}` : "";

    let summary = `  ${icon} ${roleTag}${cDim(this.name)}`;
    if (argHint) summary += ` ${cGray(argHint)}`;
    summary += dur;
    if (!expanded && failed && this.outputPreview) {
      summary += ` ${cRed("— " + oneLine(this.outputPreview, 80))}`;
    }

    const lines = [truncateToWidth(summary, width)];
    if (expanded) {
      const innerW = Math.max(2, width - 6);
      const argKeys = Object.keys(this.args || {});
      if (argKeys.length > 0) {
        const argLines = this.formatArgs().split("\n");
        for (const al of argLines.slice(0, 8)) {
          for (const w of wrapTextWithAnsi(al, innerW)) {
            lines.push(`    ${cGray("│")} ${cGray(w)}`);
          }
        }
        if (argLines.length > 8) {
          lines.push(`    ${cGray("│ …")}`);
        }
      }
      if (this.outputPreview) {
        // Ctrl+O: up to 40 output lines (the host sends up to 4000 characters); unified diffs are coloured
        const clean = sanitizeTerminalText(this.outputPreview).replace(/^\n+|\s+$/g, "");
        const allOut = clean.split("\n");
        const outLines = allOut.slice(0, TOOL_OUTPUT_LINES_EXPANDED);
        // a failed call can still print a patch (git diff --no-index exits 1): its diff lines keep their colours,
        // the rest of a failed call's output stays red
        const isDiff = looksLikeDiff(clean);
        const plainColor = this.status === "failed" ? cRed : cDim;
        for (const ol of outLines) {
          const colorFn = (isDiff && diffLineColor(ol)) || plainColor;
          // wrap the plain text first, colour each piece after: no escape sequence is ever split by the wrap
          for (const w of wrapTextWithAnsi(ol, innerW)) {
            lines.push(`    ${cGray("┆")} ${colorFn(w)}`);
          }
        }
        if (allOut.length > outLines.length) {
          lines.push(`    ${cGray(`┆ … 另有 ${allOut.length - outLines.length} 行未显示`)}`);
        }
      }
    }
    this._cache = clampLines(lines, width);
    this._cacheW = width;
    this._cacheExpanded = expanded;
    return this._cache;
  }
}

class NoticeBlock {
  constructor(badge, text, colorFn = cDim) {
    this.badge = badge;
    this.text = String(text || "");
    this.colorFn = colorFn;
    this._cache = null;
    this._cacheW = 0;
  }
  invalidate() {
    this._cache = null;
  }
  render(width) {
    if (this._cache && this._cacheW === width) return this._cache;
    const innerW = Math.max(2, width - 4);
    const out = [];
    const lines = this.text.split("\n");
    lines.forEach((line, idx) => {
      let prefix = idx === 0 && this.badge ? `${this.badge} ` : "  ";
      if (idx === 0 && this.badge && innerW - visibleWidth(prefix) < 8) {
        // A14: a badge too wide to share a narrow pane with its text gets a line of its own
        out.push(` ${this.badge}`);
        prefix = "  ";
      }
      const wrapped = wrapTextWithAnsi(line, Math.max(2, innerW - visibleWidth(prefix)));
      wrapped.forEach((w, j) => {
        out.push(` ${j === 0 ? prefix : "  "}${this.colorFn(w)}`);
      });
    });
    this._cache = clampLines(out, width);
    this._cacheW = width;
    return this._cache;
  }
}

// The principal's prompts waiting behind the running turn, shown just above the editor (nothing when empty).
class PendingQueueBlock {
  constructor(state) {
    this.state = state;
  }
  invalidate() {}
  render(width) {
    const items = Array.isArray(this.state.queuedItems) ? this.state.queuedItems : [];
    if (items.length === 0) return [];
    const w = Math.max(0, Math.floor(width));
    const out = [truncateToWidth(` ${cBoldYellow("≡ 排队")} ${cGray(`${items.length} 条 · 当前轮次结束后依次执行`)}`, w)];
    const shown = items.slice(0, QUEUE_PANEL_MAX_ROWS);
    shown.forEach((item, idx) => {
      const num = cYellow(`${idx + 1}.`);
      const preview = oneLine(item?.preview ?? item?.text ?? "", 200) || cGray("(空)");
      out.push(truncateToWidth(`   ${num} ${preview}`, w));
    });
    if (items.length > shown.length) {
      out.push(truncateToWidth(`   ${cGray(`… 还有 ${items.length - shown.length} 条`)}`, w));
    }
    out.push(truncateToWidth(`   ${cGray(QUEUE_PANEL_HINT)}`, w));
    return clampLines(out, w);
  }
}

// Summary labels are unstyled, single-line strings from statusline.json.
function footerText(value, maxLength = 80) {
  return typeof value === "string"
    ? value.replace(/\p{Cc}/gu, " ").replace(/\s+/g, " ").trim().slice(0, maxLength)
    : "";
}

const serveCount = (n) => Number.isSafeInteger(n) && n > 0 ? n : 0;

function serveActivity(parts, entries) {
  let count = 0;
  for (const work of Array.isArray(entries) ? entries : []) {
    let label;
    if (work?.kind === "try") {
      const lane = footerText(work.lane, 20);
      if (lane) label = `工作线${lane}试跑`;
    } else if ((work?.kind === "release" || work?.kind === "watch") && serveCount(work.id)) {
      label = `发布#${work.id}${work.kind === "release" ? "进行中" : "监测"}`;
    }
    if (!label) continue;
    if (count < 2) parts.push(cCyan(label));
    count++;
  }
  if (count > 2) parts.push(cGray(`+${count - 2}项`));
  return count;
}

function footerParts(parts, width) {
  let line = parts[0];
  for (const part of parts.slice(1)) {
    if (visibleWidth(line) + 1 + visibleWidth(part) > width) break;
    line += ` ${part}`;
  }
  return line;
}

function footerRight(left, right, width) {
  const gap = width - visibleWidth(left) - visibleWidth(right) - 1;
  return right && gap >= 2 ? left + " ".repeat(gap) + right + " " : left;
}

function footerRow(parts, right, width) {
  const left = parts.join(" ");
  return visibleWidth(left) <= width ? footerRight(left, right, width) : footerParts(parts, width);
}

class FooterBar {
  constructor(state) {
    this.state = state;
  }
  invalidate() {}
  render(width) {
    const snap = this.state.snapshot || {};
    const line1 = this.renderDesk(width);
    const line2 = this.renderSession(snap, width);
    const line3 = this.renderInteraction(snap, width);
    return clampLines(line3 ? [line1, line2, line3] : [line1, line2], width);
  }

  renderDesk(width) {
    const serve = this.state.serveSummary || {};
    const deskLabel = footerText(serve.desk) || footerText(this.state.deskName) || "desk";
    const dot = this.state.connected ? (this.state.busy ? cYellow("●") : cGreen("●")) : cGray("○");
    const parts = [];
    let cost = "";
    let noChannel = "";
    const age = Number.isFinite(serve.at) ? Date.now() / 1000 - serve.at : null;
    if (age === null) {
      parts.push(cRed("后台未运行"));
    } else if (age > 120) {
      parts.push(cRed(`后台停更 ${Math.floor(age / 60)}m`));
    } else {
      if (serve.paused === true) parts.push(cBoldRed("派发暂停"));
      if (serve.disk_low === true) parts.push(cBoldRed("磁盘低"));
      if (serve.memory_low === true) parts.push(cBoldRed("内存低"));
      if (Number.isFinite(serve.api_errors_since) && serve.api_errors_since > 0) {
        const since = new Date(serve.api_errors_since * 1000);
        if (Number.isFinite(since.getTime())) {
          const time = [since.getHours(), since.getMinutes()].map((n) => String(n).padStart(2, "0")).join(":");
          parts.push(cBoldRed(`API出错(${time})`));
        }
      }
      const push = Array.isArray(serve.push_failed)
        ? serve.push_failed.filter((s) => typeof s === "string" && /^[A-Za-z0-9_-]{1,20}$/.test(s)).slice(0, 5)
        : [];
      if (push.length) parts.push(cBoldRed(`推送失败:${push.join(",")}`));
      for (const [key, label, color] of [
        ["releases", "发布", cBoldMagenta],
        ["todos", "待办", cBoldRed],
        ["running", "进行", cBoldCyan],
        ["queued", "待跑", cCyan],
        ["review", "待审", cBoldYellow],
        ["failed_24h", "24h失败", cRed],
      ]) {
        const count = serveCount(serve[key]);
        if (count) parts.push(color(`${label}:${count}`));
      }
      const atWork = serveActivity(parts, serve.at_work);
      if (!serveCount(serve.running) && !serveCount(serve.queued) && !atWork) parts.push(cGray("空闲"));
      if (serve.no_channel === true) noChannel = cGray("无提醒渠道");
      if (Number.isFinite(serve.usd_24h) && serve.usd_24h >= 0) cost = cDim(`24h $${Math.round(serve.usd_24h)}`);
    }

    // Keep room for the first status even when a long desk name fills a narrow pane.
    const deskWidth = Math.max(1, width - 6 - visibleWidth(parts[0]));
    const head = ` ${dot} ${cBold(truncateToWidth(deskLabel, deskWidth, "…"))} ${cGray("·")} ${parts[0]}`;
    parts[0] = head;
    const left = parts.join(" ");
    if (visibleWidth(left) > width) return footerParts(parts, width);
    const withCost = footerRight(left, cost, width);
    if (noChannel) {
      const withChannel = `${left} ${noChannel}`;
      if (visibleWidth(withChannel) <= width) {
        const both = footerRight(withChannel, cost, width);
        if (withCost === left || both !== withChannel) return both;
      }
    }
    return withCost;
  }

  renderSession(snap, width) {
    const model = footerText(snap.model);
    const effort = footerText(snap.thought_level, 20) || "default";
    let modelPart = model ? `${cBold(model)} ${cDim(`(${effort})`)}` : cDim("connecting…");
    const aa = snap.auto_approve || {};
    const denyN = Number(aa.tier0_deny || 0) + Number(aa.tier2_deny || 0)
      + Number(aa.fallback_denials || 0) + Number(aa.lockdown_denials || 0);
    const chN = this.state.connected && Array.isArray(snap.challenges) ? snap.challenges.length : 0;
    const lockdown = Array.isArray(snap.approval_lockdown) && snap.approval_lockdown.length > 0;
    const lock = lockdown ? cBoldRed("[锁死]") : "";
    if (lock && visibleWidth(modelPart) + 2 + visibleWidth(lock) > width) {
      modelPart = truncateToWidth(modelPart, Math.max(1, width - visibleWidth(lock) - 2), "…");
    }
    const parts = [` ${modelPart}`];
    if (lock) parts.push(lock);
    if (denyN > 0) parts.push(cRed(`拒:${denyN}`));
    if (chN > 0) parts.push(cBoldYellow(`待批:${chN}`));
    if (currentBusySubmitMode(this.state) === "queue") parts.push(cYellow("输入:排队"));
    const approvalMode = footerText(aa.mode, 20);
    if (approvalMode && approvalMode !== "auto" && approvalMode !== "autonomous") {
      parts.push(cYellow(`审批:${approvalMode}`));
    }
    const ka = snap.keepalive;
    if (ka && typeof ka === "object") {
      if (ka.state === "pinging") {
        parts.push(cCyan("cache:ping…"));
      } else if (ka.state === "active") {
        const sec = ka.next_ping_in_sec != null ? Math.max(0, Math.round(Number(ka.next_ping_in_sec))) : null;
        const cd = sec != null ? `${Math.floor(sec / 60)}m${String(sec % 60).padStart(2, "0")}s` : "on";
        const hits = Number(ka.cache_hits || 0);
        const wMark = ka.workers_extending ? "+w" : "";
        parts.push(cCyan(`cache:${cd}${hits > 0 ? `(${hits}✓)` : ""}${wMark}`));
      } else if (ka.state === "paused") {
        parts.push(cGray(`cache:暂停(${footerText(ka.paused_reason, 40) || "idle"})`));
      } else if (ka.state === "standby") {
        parts.push(cGray("cache:待机"));
      } else if (ka.state === "off") {
        parts.push(cGray("cache:关"));
      }
    }
    const helpers = Array.isArray(snap.active_helpers) ? snap.active_helpers : [];
    if (helpers.length > 0) {
      parts.push(cMagenta(`helpers:${helpers.map((h) => `${footerText(h.role, 40)}${h.background ? "(bg)" : ""}`).join(",")}`));
    }

    const used = Number(snap.context_used || 0);
    const size = Math.max(1, Number(snap.context_size || 1_048_576));
    const pct = (used / size) * 100;
    const limits = snap.context_limits || {};
    const warnTok = limits.warn_tokens != null ? Number(limits.warn_tokens) : 340_000;
    const hardTok = limits.hard_rotate_tokens != null ? Number(limits.hard_rotate_tokens) : 440_000;
    let ctxText = `ctx ${fmtTokens(used)}/${fmtTokens(size)} (${pct.toFixed(1)}%)`;
    if (hardTok > 0 && used >= hardTok) ctxText = cBoldRed(ctxText + " [ROTATE]");
    else if (warnTok > 0 && used >= warnTok) ctxText = cBoldYellow(ctxText + " [HIGH]");
    else ctxText = cDim(ctxText);
    return footerRow(parts, ctxText, width);
  }

  renderInteraction(snap, width) {
    const parts = [];
    const toolDetails = { latest: "工具详情:最近/失败", all: "工具详情:全开" }[this.state.toolDetailMode];
    if (toolDetails) parts.push(cCyan(toolDetails));
    const pendingSteers = Number(snap.pending_steers || 0);
    const steer = pendingSteers > 0 ? cYellow(`引导:${pendingSteers}`) : "";
    if (this.state.queuedPrompts > 0) {
      const queue = cYellow(`排队:${this.state.queuedPrompts}`);
      if (!steer || visibleWidth(` ${[...parts, queue, steer].join(" ")}`) <= width) parts.push(queue);
    }
    if (steer) parts.push(steer);
    const pause = footerText(snap.inbox_retry_paused, 40);
    if (pause) parts.push(cBoldYellow(`收件箱暂停(${pause})`));
    const inbox = Number(snap.inbox_pending);
    if (Number.isFinite(inbox) && inbox > 0) parts.push(cCyan(`收件箱:${inbox}`));
    const stall = snap.stall || {};
    if (stall.stalled) parts.push(cBoldYellow(`[STALL ${Math.round(Number(stall.elapsed_sec || 0))}s]`));
    if (!parts.length) return "";
    parts[0] = ` ${parts[0]}`;
    return footerParts(parts, width);
  }
}

class InputHintLine {
  constructor(state) {
    this.state = state;
  }
  invalidate() {}
  render(width) {
    const w = Math.max(0, Math.floor(Number(width) || 0));
    let hint = "";
    if (this.state.disconnected) hint = cDim("Enter/q/Ctrl+C 退出");
    else if (this.state.ctrlCHint) hint = cYellow("再按一次 Ctrl+C 退出");
    else if (this.state.connected) {
      const paste = cCyan("Ctrl+V 贴图");
      const actions = cGray("Ctrl+O 工具 · /help · /quit");
      const options = this.state.snapshot?.clipboard_has_image
        ? [paste + cGray(" · ") + actions, paste + cGray(" · /help"), paste]
        : [actions, cGray("/help · /quit")];
      hint = options.find((option) => visibleWidth(option) <= w) || "";
    }
    const [line] = clampLines([hint], w);
    return [line ? " ".repeat(w - visibleWidth(line)) + line : ""];
  }
}

class FramedOverlay {
  constructor({ title, subtitle = "", list, borderColorFn = cCyan, footerHint = "", wrapFooter = false }) {
    this.title = title;
    this.subtitle = subtitle;
    this.list = list;
    this.borderColorFn = borderColorFn;
    this.footerHint = footerHint;
    this.wrapFooter = wrapFooter;
  }
  invalidate() {
    this.list?.invalidate();
  }
  handleInput(data) {
    this.list?.handleInput(data);
  }
  footerRows(width) {
    if (!this.wrapFooter) return [this.footerHint];
    const rows = [];
    for (const hint of this.footerHint.split(" · ")) {
      const joined = `${rows.at(-1)} · ${hint}`;
      if (rows.length && visibleWidth(joined) <= width) rows[rows.length - 1] = joined;
      else rows.push(...wrapTextWithAnsi(hint, Math.max(1, width)));
    }
    return rows;
  }
  render(width) {
    const w = Math.max(4, Math.floor(width));
    const inner = Math.max(0, w - 4);
    const b = this.borderColorFn;
    const out = [];
    const titleStr = truncateToWidth(` ${this.title} `, Math.max(0, w - 4), "");
    const titleW = visibleWidth(titleStr);
    const topFill = Math.max(0, w - 3 - titleW);
    out.push(b("╭─") + cBold(titleStr) + b("─".repeat(topFill) + "╮"));

    const pushRow = (content) => {
      const clipped = truncateToWidth(content, inner);
      const pad = Math.max(0, inner - visibleWidth(clipped));
      out.push(`${b("│")} ${clipped}${" ".repeat(pad)} ${b("│")}`);
    };

    if (this.subtitle) {
      pushRow(cDim(this.subtitle));
    }
    const footerRows = this.footerRows(inner);
    if (this.list) {
      for (const line of this.list.render(inner, footerRows.length - 1)) {
        pushRow(line);
      }
    }
    if (this.footerHint) {
      out.push(b("├" + "─".repeat(w - 2) + "┤"));
      for (const line of footerRows) pushRow(cGray(line));
    }
    out.push(b("╰" + "─".repeat(w - 2) + "╯"));
    return clampLines(out, width);
  }
}

class ResumeSelectList extends SelectList {
  render(width) {
    if (width >= 76) return super.render(width);
    // SelectList renders labels alone at 40 columns or fewer. Give the selected session's details their own row.
    const labels = super.render(Math.min(width, 40));
    const details = this.getSelectedItem()?.description || "";
    return [...labels, ...wrapTextWithAnsi(details, width).map(cDim)];
  }
}

// The /approve picker: one row per challenge, "[risk] short-id tool" (the risk first, so a 20-column pane still
// shows it), then the selected challenge's ID, command preview, reason and cwd on rows of their own.
//
// Height: the TUI cuts an overlay at its maxHeight. The list gets rowBudget() rows (the overlay's height less its
// frame and any wrapped hint rows). The details shrink to keep the selected challenge, reason and cwd visible.
const APPROVE_PICKER_MAX_HEIGHT_PCT = 80;
const FRAME_CHROME_ROWS = 5;  // FramedOverlay: top border, subtitle, footer rule, footer hint, bottom border
const QUEUE_PICKER_MAX_HEIGHT_PCT = 80;
const CHALLENGE_DETAIL_CAPS = [
  { role: true, id: 2, preview: 3, reason: 2, cwd: 6 },
  { role: true, id: 1, preview: 2, reason: 2, cwd: 4 },
  { role: true, id: 1, preview: 1, reason: 1, cwd: 3 },
  { role: false, id: 1, preview: 1, reason: 1, cwd: 2 },
  { role: false, id: 0, preview: 1, reason: 1, cwd: 2 },
  { role: false, id: 0, preview: 0, reason: 1, cwd: 1 },
];

class ChallengeSelectList extends SelectList {
  constructor(items, maxVisible, theme, layout = {}, rowBudget = () => Infinity) {
    super(items, maxVisible, theme, layout);
    this.maxListRows = Math.max(1, Math.floor(Number(maxVisible) || 1));
    this.rowBudget = rowBudget;
  }
  detailRows(d, innerW, caps) {
    const detail = (label, text, maxRows) => {
      if (maxRows <= 0) return [];
      const content = `${label} ${text}`;
      if (maxRows === 1) return [`  ${cDim(truncateToWidth(content, innerW, "…"))}`];
      const wrapped = wrapTextWithAnsi(content, innerW);
      const shown = wrapped.slice(0, maxRows);
      if (wrapped.length > shown.length) shown[shown.length - 1] = truncateToWidth(`${shown.at(-1)}…`, innerW, "…");
      return shown.map((line) => `  ${cDim(line)}`);
    };
    const out = caps.role ? [`  ${challengeRiskBadge(d.risk)} ${cDim(oneLine(d.role, 24))}`] : [];
    out.push(...detail("ID", d.id, caps.id));
    if (d.preview) out.push(...detail("命令", d.preview, caps.preview));
    if (d.reason) out.push(...detail("原因", d.reason, caps.reason));
    out.push(...detail("cwd", d.cwd || "（未记录）", caps.cwd));
    return out;
  }
  handleInput(data) {
    if (matchesKey(data, "d")) {
      const item = this.getSelectedItem();
      if (item) this.onDismiss?.(item);
      return;
    }
    super.handleInput(data);
  }
  render(width, extraFrameRows = 0) {
    const w = Math.max(1, Math.floor(width));
    const d = this.getSelectedItem()?.details;
    if (!d) return super.render(w);
    const innerW = Math.max(1, w - 2);
    const n = (this.filteredItems ?? this.items).length;
    const rawBudget = Math.floor(Number(this.rowBudget()) - extraFrameRows);
    const budget = Number.isFinite(rawBudget) ? Math.max(1, rawBudget) : Infinity;
    const listRows = (visible) => visible + (n > visible ? 1 : 0);  // the real SelectList adds "(i/n)" when it scrolls
    let details = this.detailRows(d, innerW, CHALLENGE_DETAIL_CAPS[0]);
    for (const caps of CHALLENGE_DETAIL_CAPS) {
      details = this.detailRows(d, innerW, caps);
      if (details.length + listRows(1) <= budget) break;
    }
    let visible = Math.max(1, Math.min(this.maxListRows, n));
    while (visible > 1 && listRows(visible) + details.length > budget) visible -= 1;
    this.maxVisible = visible;
    let out = [...super.render(w), ...details];
    // a pane too short even for that: keep the bottom rows, where the cwd is
    if (out.length > budget) out = out.slice(out.length - budget);
    return clampLines(out, w);
  }
}

// The approve picker's second step: the chosen challenge as `/approval <id>` prints it (the host's text: every
// argument, known keys replaced, notes on what differs from what is granted), wrapped and never cut, scrolled with ↑↓
// PgUp/PgDn Home/End. y grants once the text has arrived and its last row has been on screen, unless the text says
// some values were nested too deep to show (then y is refused); Enter does nothing here, so a double Enter never
// grants; Esc closes without granting.
class ApprovalConfirmView {
  constructor(rowBudget = () => Infinity) {
    this.rowBudget = rowBudget;
    this.status = "loading";  // "loading" until the host's text arrives, then "ready", or "gone" (no such challenge)
    this.text = "";
    this.offset = 0;
    this.page = 1;
    this.maxOffset = 0;
    this.seenEnd = false;
    this.needsEnd = false;  // y was pressed before the end was seen
    this.incomplete = false;  // the text says some values are not shown: y never grants
    this.refused = false;  // y was pressed on such a text
  }
  setDetail(ok, text) {
    this.status = ok ? "ready" : "gone";
    this.text = ok ? sanitizeApprovalText(text) : "";
    this.incomplete = ok && APPROVAL_NESTING_NOTE.test(this.text);
    this.offset = 0;
    this.seenEnd = false;
    this.needsEnd = false;
    this.refused = false;
  }
  invalidate() {}
  rows(width) {
    if (this.status === "loading") return [cDim("正在读取完整参数…（读取完成前不能放行）")];
    if (this.status === "gone") return [cYellow("该挑战已不在待处理列表中，无法放行。")];
    const out = this.incomplete
      ? wrapTextWithAnsi("有参数值嵌套过深，未显示（见末尾说明）：此处不能放行。", width).map((row) => cYellow(row))
      : [];
    for (const line of this.text.split("\n")) {
      for (const row of wrapTextWithAnsi(line, width)) {
        if (visibleWidth(row) <= width) {
          out.push(row);
          continue;
        }
        // a row the wrap could not break (one long word): split it by characters, so nothing is ever cut
        let cur = "";
        for (const ch of row) {
          if (cur && visibleWidth(cur + ch) > width) {
            out.push(cur);
            cur = "";
          }
          cur += ch;
        }
        out.push(cur);
      }
    }
    return out;
  }
  render(width, extraFrameRows = 0) {
    const w = Math.max(1, Math.floor(width));
    const all = this.rows(w);
    const rawBudget = Math.floor(Number(this.rowBudget()) - extraFrameRows);
    const budget = Number.isFinite(rawBudget) ? Math.max(2, rawBudget) : Infinity;
    const refusal = "不能放行：有值嵌套过深未显示";
    if (all.length + (this.refused ? 1 : 0) <= budget) {
      this.offset = 0;
      this.maxOffset = 0;
      this.page = all.length;
      if (this.status === "ready") this.seenEnd = true;
      return clampLines(this.refused ? [...all, cYellow(refusal)] : all, w);
    }
    this.page = Math.max(1, budget - 1);  // one row says where in the text this is
    this.maxOffset = all.length - this.page;
    this.offset = Math.min(Math.max(0, this.offset), this.maxOffset);
    if (this.status === "ready" && this.offset >= this.maxOffset) this.seenEnd = true;
    const where = `第 ${this.offset + 1}–${this.offset + this.page} 行 / 共 ${all.length} 行`;
    // y refused, or y before the end was seen: the message leads the row, so a narrow pane still shows it
    let status = cGray(`(${where} · ${this.seenEnd ? "↑↓ 滚动" : "↓ PgDn End 看完全部"})`);
    if (this.refused) status = cYellow(`${refusal} · ${where}`);
    else if (this.needsEnd && !this.seenEnd) status = cYellow(`先滚到末尾（End）再按 y · ${where}`);
    return clampLines([...all.slice(this.offset, this.offset + this.page), status], w);
  }
  handleInput(data) {
    if (keyIs(data, "escape")) {
      this.onCancel?.();
      return;
    }
    if (keyIs(data, "y")) {
      if (this.status !== "ready") return;
      if (this.incomplete) this.refused = true;
      else if (this.seenEnd) this.onConfirm?.();
      else this.needsEnd = true;
      return;
    }
    let offset = this.offset;
    if (keyIs(data, "up")) offset -= 1;
    else if (keyIs(data, "down")) offset += 1;
    else if (keyIs(data, "pageUp", "\x1b[5~")) offset -= this.page;
    else if (keyIs(data, "pageDown", "\x1b[6~") || keyIs(data, "space", " ")) offset += this.page;
    else if (keyIs(data, "home", "\x1b[H", "\x1bOH", "\x1b[1~")) offset = 0;
    else if (keyIs(data, "end", "\x1b[F", "\x1bOF", "\x1b[4~")) offset = this.maxOffset;
    this.offset = Math.min(Math.max(0, offset), this.maxOffset);
  }
}

class QueueSelectList extends SelectList {
  constructor(items, terminal) {
    super(items, items.length, SELECT_LIST_THEME);
    this.terminal = terminal;
  }
  handleInput(data) {
    const action = Object.keys(QUEUE_PICKER_ACTIONS).find((key) => matchesKey(data, key));
    if (action) {
      const item = this.getSelectedItem();
      if (item) this.onAction?.(item, QUEUE_PICKER_ACTIONS[action]);
      return;
    }
    super.handleInput(data);
  }
  render(width, extraFrameRows = 0) {
    const rows = this.terminal.rows;
    if (rows > 0) {
      const budget = Math.floor(rows * QUEUE_PICKER_MAX_HEIGHT_PCT / 100) - FRAME_CHROME_ROWS - extraFrameRows;
      this.maxVisible = this.items.length <= budget ? this.items.length : Math.max(1, budget - 1);
    }
    return super.render(width);
  }
}

const QUEUE_PICKER_ACTIONS = {
  t: { type: "queue_top", steer: false },
  e: { type: "queue_edit" },
  d: { type: "queue_drop" },
};

// ── Main application ────────────────────────────────────────────────────────
function main() {
  const { socketPath, tokenFile } = parseArgs(process.argv);
  let bridgeToken = "";
  try {
    bridgeToken = readTokenFile(tokenFile);
  } catch (err) {
    process.stderr.write(`hansa-pi-tui: cannot read the bridge token: ${String(err?.message || err)}\n`);
    process.exit(2);
    return;
  }

  const state = {
    deskName: "Hansa",
    deskRoot: process.cwd(),
    lanes: [],
    snapshot: {},
    serveSummary: {},
    models: [],
    efforts: [
      { value: "low", label: "low", description: "快速响应" },
      { value: "medium", label: "medium", description: "均衡推理" },
      { value: "high", label: "high", description: "深度推理" },
      { value: "xhigh", label: "xhigh", description: "最高档推理" },
    ],
    connected: false,
    disconnected: false,
    busy: false,
    busySubmitMode: "steer",
    busySince: 0,
    queuedPrompts: 0,
    queuedItems: [],
    helperRuns: new Map(), // run_id, session_id, or helper role -> live progress
    toolDetailMode: "off",
    ctrlCHint: false,
    ctrlCTimer: null,
  };

  const terminal = new ProcessTerminal();
  const tui = new TuiMainScreen(terminal, true);
  tui.setClearOnShrink(true);

  // /login: while agy's sign-in owns the terminal nothing is drawn (events still update state, rendered on resume)
  let ttySuspended = false;
  const renderNow = tui.requestRender.bind(tui);
  tui.requestRender = (...args) => {
    if (!ttySuspended) renderNow(...args);
  };

  const headerBanner = new HeaderBanner(state);
  const transcriptContainer = new Container();
  const activityContainer = new Container();
  const activitySpacer = {
    invalidate() {},
    render: () => activityContainer.children.length || state.queuedItems.length ? [""] : [],
  };
  const editor = new Editor(tui, EDITOR_THEME, { paddingX: 1, autocompleteMaxVisible: 8 });
  const footerBar = new FooterBar(state);
  const queuePanel = new PendingQueueBlock(state);
  const inputHintLine = new InputHintLine(state);

  tui.addChild(headerBanner);
  tui.addChild(transcriptContainer);
  tui.addChild(activitySpacer);
  tui.addChild(activityContainer);
  tui.addChild(queuePanel);
  tui.addChild(inputHintLine);
  tui.addChild(editor);
  tui.addChild(footerBar);
  tui.setFocus(editor);

  // Active streaming state
  let activeMarkdown = null;
  let activeMarkdownBuf = "";
  let activeLoader = null;
  let activeLoaderTimer = null;
  let activeThoughtSnippet = "";
  let activeToolLabel = "";
  const toolBlocks = new Map();
  const allToolBlocks = [];

  // Slash-command pickers
  let activeOverlayHandle = null;
  let pendingResume = false;
  let pendingApprovalDetail = null;  // the approve confirmation waiting for, or showing, the host's text: { id, view }

  // the account notice (quota / sign-in / billing) is shown once per turn, whichever of turn_end and the host's
  // auth_notice brings it first
  let turnSeq = 0;
  let authNoticeTurn = -1;

  // Socket connection to Python Host
  let sock = null;
  let exiting = false;
  let gracefulShutdown = false;

  function sendJson(obj) {
    if (state.disconnected || !sock || sock.destroyed) return;
    try {
      sock.write(JSON.stringify(obj) + "\n");
    } catch {
      // Ignore broken pipe during teardown
    }
  }

  const keepaliveOptions = [
    { value: "on", description: "开启保活并刷新空闲计时" },
    { value: "off", description: "关闭本次会话缓存保活" },
    { value: "status", description: "查看保活状态与命中统计" },
    { value: "30m", description: "保活最长空闲 30 分钟" },
    { value: "1h", description: "保活最长空闲 1 小时" },
    { value: "2h", description: "保活最长空闲 2 小时" },
    { value: "now", description: "立即执行一次静默保活探测" },
  ];
  const slashCommands = [
    {
      name: "model",
      description: "切换协调席模型（无参数打开列表）",
      argumentHint: "[model-id]",
      getArgumentCompletions: (prefix) => {
        const items = (state.models || []).map((m) => ({
          value: m.value,
          label: m.label || m.value,
          description: m.description || (m.value === state.snapshot?.model ? "当前" : ""),
        }));
        if (!prefix) return items;
        const low = prefix.toLowerCase();
        return items.filter(
          (i) => i.value.toLowerCase().includes(low) || i.label.toLowerCase().includes(low),
        );
      },
    },
    {
      name: "effort",
      description: "切换推理档位（无参数打开列表）",
      argumentHint: "[low|medium|high|xhigh]",
      getArgumentCompletions: (prefix) => {
        const items = (state.efforts || []).map((e) => ({
          value: e.value,
          label: e.label || e.value,
          description: e.description || "",
        }));
        if (!prefix) return items;
        const low = prefix.toLowerCase();
        return items.filter((i) => i.value.toLowerCase().startsWith(low));
      },
    },
    {
      name: "approval",
      description: "查看最近的拒绝和一次性挑战，或忽略挑战",
      argumentHint: "[id]",
      additionalArgumentHints: ["dismiss <id|last>"],
    },
    {
      name: "autoreview",
      description: "查看自动批准状态、计数、预算或解除锁定",
      argumentHint: "[status|unlock]",
      getArgumentCompletions: (prefix) => [
        { value: "status", label: "status", description: "查看自动批准状态" },
        { value: "unlock", label: "unlock", description: "解除协调席及所有助手的锁定" },
      ].filter((item) => item.value.startsWith(prefix.toLowerCase())),
    },
    {
      name: "approve",
      description: "一次性放行被拒绝的调用（无参数或 Ctrl+G 打开挑战列表）",
      argumentHint: "[<id>|last]",
      additionalArgumentHints: ["dismiss <id|last>"],
      getArgumentCompletions: (prefix) => {
        const chs = Array.isArray(state.snapshot?.challenges) ? state.snapshot.challenges : [];
        const items = [{ value: "last", label: "last", description: "按 Enter 时列表中最新的挑战" }];
        for (const c of chs) {
          const id = String(c?.tool_call_id || "");
          if (!id) continue;
          items.push({ value: id, label: id, description: `${oneLine(c.tool_name, 40)} (${oneLine(c.risk, 20)})` });
        }
        if (!prefix) return items;
        return items.filter((i) => i.value.startsWith(prefix));
      },
    },
    {
      name: "steer",
      description: "在下一次工具调用完成后送达引导，或用 --cancel 立即中断并优先发送",
      argumentHint: "<text>",
      additionalArgumentHints: ["--cancel <text>", "mode [steer|inject|queue]"],
      getArgumentCompletions: (prefix) => "mode".startsWith(prefix.toLowerCase())
        ? [{ value: "mode", label: "mode", description: "查看或切换运行中的 Enter 行为" }] : [],
    },
    {
      name: "mode",
      description: "查看或保存运行中的 Enter 行为（Shift+Tab 切换）",
      argumentHint: "[steer|inject|queue]",
      getArgumentCompletions: (prefix) => ["steer", "queue"]
        .filter((value) => value.startsWith(prefix.toLowerCase()))
        .map((value) => ({ value, label: value })),
    },
    {
      name: "queue",
      description: "追加或选择排队的请求，也可按编号删除、编辑、置顶或中断当前轮次并优先发送",
      argumentHint: "[clear|drop <n>|edit <n>|top <n>]",
      additionalArgumentHints: ["add <text>", "steer <n>"],
      getArgumentCompletions: (prefix) => [
        { value: "add", label: "add", description: "将请求追加到队尾" },
        { value: "clear", label: "clear", description: "清空全部排队的请求" },
        { value: "drop", label: "drop", description: "删除指定编号的请求" },
        { value: "edit", label: "edit", description: "撤回指定编号的请求以便编辑" },
        { value: "top", label: "top", description: "将指定编号的请求置顶" },
      ].filter((item) => item.value.startsWith(prefix.toLowerCase())),
    },
    { name: "paste-image", description: "粘贴剪贴板图片并插入其路径" },
    { name: "compact", description: "保存项目记忆并压缩上下文" },
    { name: "clear", description: "保存项目记忆并开启全新会话" },
    { name: "resume", description: "恢复或切换历史协调席会话（无参数打开选择器）", argumentHint: "[id|last]" },
    { name: "handoff", description: "将本地会话摘要交接到新会话（默认最近一次）", argumentHint: "[last|<id>]" },
    {
      name: "keepalive",
      description: "开启、关闭或查看缓存保活，设置 30 分钟、1 小时或 2 小时的空闲时限，或立即探测",
      argumentHint: `[${keepaliveOptions.map((item) => item.value).join("|")}]`,
      getArgumentCompletions: (prefix) => keepaliveOptions
        .filter((item) => item.value.startsWith(prefix.toLowerCase()))
        .map((item) => ({ ...item, label: item.value })),
    },
    { name: "login", description: "在本终端登录 Antigravity 以切换账号，成功后自动重连" },
    { name: "reconnect", description: "在别处登录后重连：重启协调席、分类器与助手的 agy 进程" },
    { name: "status", description: "查看工作台与自动批准详细状态" },
    {
      name: "tools",
      description: "切换工具详情（关闭 → 最近/失败 → 全开，Ctrl+O），或查看最近一次调用的完整详情",
      argumentHint: "[last|off|latest|all]",
      getArgumentCompletions: (prefix) => ["last", ...TOOL_DETAIL_MODES]
        .filter((value) => value.startsWith(prefix.toLowerCase()))
        .map((value) => ({ value, label: value })),
    },
    { name: "cancel", description: "取消当前正在进行的轮次 (Esc)" },
    { name: "help", description: "显示快捷键与斜杠命令说明" },
    { name: "quit", description: "安全退出协调席 TUI" },
  ];
  const registeredSlashNames = new Set([...slashCommands.map((c) => c.name), ...FRONTEND_ONLY_COMMANDS]);

  function refreshAutocomplete() {
    editor.setAutocompleteProvider(
      new ArgumentAwareAutocompleteProvider(slashCommands, state.deskRoot || process.cwd()),
    );
  }

  // "/compact", "/Queue clear": a command this frontend or the host knows; "/tmp/example" and "/Users/x" are not
  function isRegisteredSlashCommand(text) {
    const m = /^\/([^\s/]+)(?=\s|$)/.exec(String(text || "").trimStart());
    return Boolean(m) && registeredSlashNames.has(m[1].toLowerCase());
  }
  refreshAutocomplete();

  function finalizeMarkdown() {
    activeMarkdown = null;
    activeMarkdownBuf = "";
  }

  function renderReplayedHistory(messages, sessionId, title, { clearTranscript, handoffFrom }) {
    if (clearTranscript) {
      finalizeMarkdown();
      transcriptContainer.clear();
      toolBlocks.clear();
      allToolBlocks.length = 0;
      activeThoughtSnippet = "";
      activeToolLabel = "";
    }

    const replay = Array.isArray(messages) ? messages : [];
    const recent = replay.slice(-12);
    const omitted = replay.length - recent.length;
    const destination = String(sessionId || "").slice(0, 8);
    const banner = [handoffFrom ? `${handoffFrom.slice(0, 8)} → ${destination}` : destination, oneLine(title)];
    if (handoffFrom) banner.push("本地历史摘要");
    if (omitted > 0) banner.push(`共 ${replay.length} 条消息，省略较早的 ${omitted} 条`);
    const badge = handoffFrom ? "[上下文交接]" : "[已恢复会话]";
    transcriptContainer.addChild(new NoticeBlock(cBoldCyan(badge), banner.filter(Boolean).join(" · ")));

    for (const { role, text } of recent) {
      if (role === "user") {
        transcriptContainer.addChild(
          text.startsWith("[hansa]") ? new InboxMessageBlock(text) : new UserMessageBlock(text),
        );
      } else if (role === "assistant") {
        transcriptContainer.addChild(new Spacer(1));
        transcriptContainer.addChild(new Markdown(text, 1, 0, MARKDOWN_THEME));
      }
    }
  }

  function updateLoaderText() {
    if (!activeLoader) return;
    if (!state.connected) {
      activeLoader.setMessage("正在连接 Antigravity ACP 协调席…");
      return;
    }
    const elapsed = state.busySince ? Math.max(0, Math.floor((Date.now() - state.busySince) / 1000)) : 0;
    const parts = [];
    if (!state.busy) parts.push(pendingResume ? RESUME_LOADING_MESSAGE : "后台助手运行中");
    else if (activeToolLabel) parts.push(`执行工具 · ${activeToolLabel}`);
    else if (activeThoughtSnippet) parts.push(`思考中 · ${activeThoughtSnippet}`);
    else parts.push("协调席运行中");
    if (elapsed > 0) parts.push(`${elapsed}s`);
    const now = Date.now();
    const runs = [...state.helperRuns.values()].filter((run) => state.busy || run.background);
    for (const run of runs) {
      const sameRole = runs.filter((other) => other.role === run.role);
      const discriminator = sameRole.length > 1 ? `#${run.ordinal}` : "";
      parts.push(formatHelperProgress(run, now, discriminator));
    }
    if (state.busy) parts.push("Esc 取消");
    activeLoader.setMessage(parts.join(" · "));
  }

  // ── Live helper progress (helper:<role> tool calls, thoughts and stalls) ──
  function helperRun(msg) {
    const key = helperRunKey(msg);
    let run = state.helperRuns.get(key);
    if (!run) {
      // tools: running tool calls, call key -> label, oldest first (calls can overlap)
      const role = helperRole(msg.role);
      const sameRole = [...state.helperRuns.values()].filter((other) => other.role === role);
      run = {
        role, runId: String(msg.run_id || ""), background: false,
        ordinal: 1 + Math.max(0, ...sameRole.map((other) => other.ordinal)),
        steps: 0, tools: new Map(), anonSeq: 0, thinking: false, stallSec: 0,
        startedAt: msg.started_at > 0 ? msg.started_at * 1000 : Date.now(),
      };
      state.helperRuns.set(key, run);
    }
    return run;
  }

  function trackHelperEvent(t, msg) {
    const role = String(msg.role || "");
    if (!isHelperRole(role)) return false;
    const run = helperRun(msg);
    const key = String(msg.tool_call_id || "");
    if (t === "tool_call") {
      run.steps += 1;
      const label = String(msg.name || msg.title || "tool");
      if (TERMINAL_TOOL_STATUSES.includes(String(msg.status || ""))) {
        // started and finished in one event: counted, never shown as running
      } else if (key) {
        run.tools.set(key, label);
      } else {
        run.anonSeq += 1;
        run.tools.set(`anon\u0000${run.anonSeq}`, label);
      }
      run.thinking = false;
      run.stallSec = 0;
    } else if (t === "tool_call_update") {
      if (TERMINAL_TOOL_STATUSES.includes(String(msg.status || ""))) {
        // only this call ends; others of the same helper keep running
        if (key) run.tools.delete(key);
        else {
          const anon = [...run.tools.keys()].find((k) => k.startsWith("anon\u0000"));
          if (anon) run.tools.delete(anon);
        }
      } else if (key) {
        const label = String(msg.title || msg.tool_name || msg.name || "");
        if (label) run.tools.set(key, label);  // an in-progress title ("Search workspace") replaces the name
      }
    } else if (t === "thought_chunk") {
      run.thinking = true;
      run.stallSec = 0;
    } else if (t === "stall_warning") {
      run.stallSec = Number(msg.elapsed_sec || 0) || 0;
    }
    refreshActivity();
    return true;
  }

  function clearForegroundHelpers() {
    for (const [key, run] of state.helperRuns) {
      if (!run.background) state.helperRuns.delete(key);
    }
  }

  function clearFinishedForegroundHelper(role) {
    if (role === null) return;
    const matches = [...state.helperRuns].filter(([, run]) => !run.background && (!role || run.role === role));
    // A status frame reconciles concurrent runs by ID when the tool update cannot identify the finished run.
    for (const [key, run] of matches) {
      if (matches.length === 1 || (role && !run.runId)) state.helperRuns.delete(key);
    }
  }

  function syncHelpersFromSnapshot(helpers) {
    if (!Array.isArray(helpers)) return;
    const activeIds = new Set(helpers.filter((helper) => helper.run_id).map(helperRunKey));
    for (const [key, run] of state.helperRuns) {
      if (run.runId && !activeIds.has(key)) state.helperRuns.delete(key);
    }
    for (const helper of helpers) {
      if (helper.background && helper.role) helperRun(helper).background = true;
    }
  }

  function refreshActivity() {
    if (!state.connected || ttySuspended) return;
    if (state.busy || pendingResume || [...state.helperRuns.values()].some((run) => run.background)) {
      if (!activeLoader) showLoader();
      updateLoaderText();
    } else if (activeLoader) {
      hideLoader();
    }
  }

  function showLoader(initialMsg) {
    if (!activeLoader) {
      activeLoader = new Loader(tui, cCyan, cDim, initialMsg || "运行中…");
      activityContainer.clear();
      activityContainer.addChild(activeLoader);
      activeLoaderTimer = setInterval(() => {
        updateLoaderText();
      }, 1000);
    } else if (initialMsg) {
      activeLoader.setMessage(initialMsg);
    }
    tui.requestRender();
  }

  function hideLoader() {
    if (activeLoaderTimer) {
      clearInterval(activeLoaderTimer);
      activeLoaderTimer = null;
    }
    if (activeLoader) {
      activeLoader.stop();
      activeLoader = null;
    }
    activityContainer.clear();
    activeThoughtSnippet = "";
    activeToolLabel = "";
    tui.requestRender();
  }

  function closeOverlay() {
    pendingApprovalDetail = null;
    if (activeOverlayHandle) {
      activeOverlayHandle.hide();
      activeOverlayHandle = null;
      tui.setFocus(editor);
      tui.requestRender();
    }
  }

  function openModelPicker() {
    const items = (state.models || []).map((m) => {
      const isCur = m.value === state.snapshot?.model;
      return {
        value: m.value,
        label: isCur ? `${m.label || m.value} ✓` : m.label || m.value,
        description: m.description || (isCur ? "当前模型" : ""),
      };
    });
    if (items.length === 0) {
      transcriptContainer.addChild(
        new NoticeBlock(cCyan("[model]"), `当前模型：${state.snapshot?.model || "未知"}（用法：/model <model-id>）`),
      );
      tui.requestRender();
      return;
    }
    closeOverlay();
    const list = new SelectList(items, Math.min(10, items.length), SELECT_LIST_THEME);
    const curIdx = items.findIndex((i) => i.value === state.snapshot?.model);
    if (curIdx >= 0) list.setSelectedIndex(curIdx);
    list.onSelect = (item) => {
      closeOverlay();
      sendJson({ type: "slash", line: `/model ${item.value}` });
    };
    list.onCancel = () => closeOverlay();
    const overlay = new FramedOverlay({
      title: "切换协调席模型",
      subtitle: `当前：${state.snapshot?.model || "未知"}`,
      list,
      borderColorFn: cCyan,
      footerHint: "↑↓ 选择 · Enter 确认 · Esc 取消",
    });
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "65%",
      minWidth: 44,
      maxHeight: "60%",
    });
  }

  function openEffortPicker() {
    const items = (state.efforts || []).map((e) => {
      const isCur = e.value === (state.snapshot?.thought_level || "");
      return {
        value: e.value,
        label: isCur ? `${e.label || e.value} ✓` : e.label || e.value,
        description: e.description || "",
      };
    });
    closeOverlay();
    const list = new SelectList(items, Math.min(8, items.length), SELECT_LIST_THEME);
    const curIdx = items.findIndex((i) => i.value === state.snapshot?.thought_level);
    if (curIdx >= 0) list.setSelectedIndex(curIdx);
    list.onSelect = (item) => {
      closeOverlay();
      sendJson({ type: "slash", line: `/effort ${item.value}` });
    };
    list.onCancel = () => closeOverlay();
    const overlay = new FramedOverlay({
      title: "切换推理档位",
      subtitle: `当前：${state.snapshot?.thought_level || "default"}`,
      list,
      borderColorFn: cCyan,
      footerHint: "↑↓ 选择 · Enter 确认 · Esc 取消",
    });
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "55%",
      minWidth: 38,
      maxHeight: "50%",
    });
  }

  function openQueuePicker() {
    closeOverlay();
    const items = state.queuedItems.map((item, index) => ({
      value: String(item.id),
      id: item.id,
      label: `${index + 1}. ${item.preview || "（空）"}`,
    }));
    if (items.length === 0) {
      addNotice(cCyan("[queue]"), "排队为空，没有待发送的请求。");
      return;
    }
    const list = new QueueSelectList(items, terminal);
    list.onAction = (item, action) => {
      closeOverlay();
      sendJson({ ...action, id: item.id });
    };
    list.onSelect = (item) => list.onAction(item, { type: "queue_top", steer: true });
    list.onCancel = closeOverlay;
    const overlay = new FramedOverlay({
      title: "排队的请求",
      subtitle: `${items.length} 条`,
      list,
      borderColorFn: cYellow,
      footerHint: "↑↓ 选择 · Enter 中断并置顶 · t 置顶 · e 编辑 · d 删除 · Esc 关闭",
      wrapFooter: true,
    });
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "85%",
      minWidth: 44,
      maxHeight: `${QUEUE_PICKER_MAX_HEIGHT_PCT}%`,
    });
  }

  // the rows the approve picker and its confirmation may use: the overlay's maxHeight share of the terminal, less the
  // frame around them
  function approveRowBudget() {
    const rows = Number(terminal.rows);
    if (!Number.isFinite(rows) || rows <= 0) return Infinity;
    return Math.floor((rows * APPROVE_PICKER_MAX_HEIGHT_PCT) / 100) - FRAME_CHROME_ROWS;
  }

  // the picker's second step: every argument of the chosen challenge, as /approval <id> prints it, before y grants
  function openApproveConfirm(item) {
    closeOverlay();
    const id = String(item.challengeId || item.value);
    const view = new ApprovalConfirmView(approveRowBudget);
    view.onConfirm = () => {
      closeOverlay();
      sendJson({ type: "slash", line: `/approve ${id}` });
    };
    view.onCancel = () => closeOverlay();
    const overlay = new FramedOverlay({
      title: "确认放行：完整参数",
      subtitle: `${challengeRiskBadge(item.details?.risk)} ${oneLine(item.value, 60)} · 只放行以下参数完全相同的一次重试`,
      list: view,
      borderColorFn: cYellow,
      footerHint: "↑↓ PgUp/PgDn Home/End 滚动 · y 允许重试一次 · Esc 取消",
      wrapFooter: true,
    });
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "80%",
      minWidth: 48,
      maxHeight: `${APPROVE_PICKER_MAX_HEIGHT_PCT}%`,
    });
    pendingApprovalDetail = { id, view, overlay };
    sendJson({ type: "approval_detail", id });
  }

  // bare /approve: pick one of the pending challenges (the host's redacted previews); Enter shows that challenge's
  // arguments in full (openApproveConfirm), where y sends /approve <id>
  function openApprovePicker() {
    const challenges = Array.isArray(state.snapshot?.challenges) ? state.snapshot.challenges : [];
    const items = [];
    for (const c of challenges) {
      const id = String(c?.tool_call_id || "");
      // granted and dismissed by the challenge's own ID only: a tool call ID can come back after /clear
      if (!id || typeof c.challenge !== "string" || !c.challenge) continue;
      const risk = oneLine(c.risk, 16) || "unknown";
      items.push({
        value: id,
        challengeId: c.challenge,
        label: `[${risk}] ${id.slice(0, 10)} ${oneLine(c.tool_name, 32) || "tool"}`,
        // the host already redacted args (public_args_preview); shown on the selected challenge's detail rows
        details: {
          id: oneLine(id, 200), risk, role: c.role, preview: formatArgsPreview(c.args),
          reason: oneLine(c.reason, 400), cwd: oneLine(c.cwd, 400),
        },
      });
    }
    if (items.length === 0) {
      transcriptContainer.addChild(
        new NoticeBlock(cCyan("[approve]"), "当前没有待处理的拒绝挑战（用法：/approve <id> 或 /approve last）"),
      );
      tui.requestRender();
      return;
    }
    closeOverlay();
    // newest first: the challenge just reported is usually the one to allow
    items.reverse();
    const list = new ChallengeSelectList(items, Math.min(8, items.length), SELECT_LIST_THEME, {}, approveRowBudget);
    list.onSelect = (item) => openApproveConfirm(item);
    list.onDismiss = (item) => {
      closeOverlay();
      sendJson({ type: "slash", line: `/approval dismiss ${item.challengeId}` });
    };
    list.onCancel = () => closeOverlay();
    const newest = challenges.at(-1) || {};
    const overlay = new FramedOverlay({
      title: "一次性放行被拒绝的调用",
      subtitle: `${items.length} 个待处理挑战 · 最新 ${oneLine(newest.tool_name, 32)} ${challengeRiskBadge(oneLine(newest.risk, 16))}`,
      list,
      borderColorFn: cYellow,
      footerHint: "↑↓ 选择 · Enter 查看完整参数 · d 忽略 · Esc 取消",
      wrapFooter: true,
    });
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "80%",
      minWidth: 48,
      maxHeight: `${APPROVE_PICKER_MAX_HEIGHT_PCT}%`,
    });
  }

  function openResumePicker(sessions) {
    if (!Array.isArray(sessions) || sessions.length === 0) {
      transcriptContainer.addChild(new NoticeBlock(cCyan("[resume]"), "当前工作台暂无可恢复的历史协调席会话"));
      tui.requestRender();
      return;
    }

    const currentSuffix = " ✓ 当前";
    const items = sessions.map((session) => {
      const shortId = session.session_id.slice(0, 8);
      const title = oneLine(session.title) || shortId;
      return {
        value: session.session_id,
        label: title + (session.current ? currentSuffix : ""),
        description: [formatSessionTimestamp(session), session.model, shortId].filter(Boolean).join(" · "),
        current: session.current,
      };
    });
    closeOverlay();
    const list = new ResumeSelectList(items, Math.min(10, items.length), SELECT_LIST_THEME, {
      minPrimaryColumnWidth: 16,
      maxPrimaryColumnWidth: 26,
      truncatePrimary: ({ text, maxWidth, item }) => item.current
        ? truncateToWidth(text.slice(0, -currentSuffix.length), maxWidth - visibleWidth(currentSuffix)) + currentSuffix
        : truncateToWidth(text, maxWidth),
    });
    const currentIndex = items.findIndex((item) => item.current);
    if (currentIndex >= 0) list.setSelectedIndex(currentIndex);
    list.onSelect = (item) => {
      closeOverlay();
      if (item.current) {
        transcriptContainer.addChild(new NoticeBlock(cCyan("[resume]"), "已在当前会话中"));
        tui.requestRender();
        return;
      }
      sendJson({ type: "slash", line: `/resume ${item.value}` });
    };
    list.onCancel = () => closeOverlay();
    const overlay = new FramedOverlay({
      title: "恢复协调席会话",
      list,
      footerHint: "↑↓ 选择 · Enter 确认 · Esc 取消",
    });
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "85%",
      minWidth: 52,
      maxHeight: "80%",
    });
  }

  function showAuthNotice(kind, text) {
    if (authNoticeTurn === turnSeq) return;
    const body = text ? String(text).replace(/^\[账号\]\s*/, "") : authErrorNotice(String(kind || ""));
    if (!body) return;
    authNoticeTurn = turnSeq;
    finalizeMarkdown();
    transcriptContainer.addChild(new NoticeBlock(cBoldYellow("[账号]"), body, cYellow));
    tui.requestRender();
  }

  // /login: give the terminal to agy's sign-in, then take it back
  function suspendTty() {
    ttySuspended = true; // first, so nothing below (or any later event) draws over the login
    closeOverlay();
    hideLoader();
    try {
      tui.stop();
    } catch {
      // the terminal is restored as far as it can be
    }
    sendJson({ type: "tty_suspended" });
  }

  function resumeTty() {
    if (!ttySuspended) return;
    ttySuspended = false;
    try {
      tui.start();
    } catch {
      // keep going: the next render tries again
    }
    refreshActivity();
    tui.requestRender();
  }

  function setToolDetailMode(mode) {
    state.toolDetailMode = mode;
    for (const tb of allToolBlocks) tb.invalidate();
    tui.requestRender();
  }

  function cycleToolDetails() {
    const current = TOOL_DETAIL_MODES.indexOf(state.toolDetailMode);
    setToolDetailMode(TOOL_DETAIL_MODES[(current + 1) % TOOL_DETAIL_MODES.length]);
  }

  function showLastTool() {
    const tb = allToolBlocks.at(-1);
    const text = tb
      ? `${oneLine(tb.name)}\n参数：\n${tb.formatArgs()}\n输出：\n${sanitizeTerminalText(tb.outputPreview) || "（无输出）"}`
      : "暂无工具调用。";
    addNotice(cCyan("[tools last]"), text);
  }

  function requestQuit() {
    if (exiting) return;
    exiting = true;
    hideLoader();
    sendJson({ type: "quit" });
    try {
      tui.stop();
    } catch {
      // Ignore terminal restore errors
    }
    try {
      sock?.end();
    } catch {
      // Ignore
    }
    process.exit(0);
  }

  // the editor's text with collapsed pastes ("[paste #1 +12 lines]") expanded back to what was pasted
  function editorFullText() {
    return typeof editor.getExpandedText === "function" ? editor.getExpandedText() : editor.getText();
  }

  // Enter as the editor submits it: not Ctrl+J (a line feed, which also reads as "enter") and not the editor's
  // "\ then Enter" newline for terminals without Shift+Enter
  function isSubmitEnter(data) {
    if (!matchesKey(data, "enter") || matchesKey(data, "ctrl+j") || data === "\n") return false;
    if (typeof editor.getCursor === "function" && typeof editor.getLines === "function") {
      const { line, col } = editor.getCursor();
      if (col > 0 && String(editor.getLines()[line] || "")[col - 1] === "\\") return false;
    }
    return true;
  }

  function editorAutocompleteOpen() {
    return typeof editor.isShowingAutocomplete === "function" && Boolean(editor.isShowingAutocomplete());
  }

  function editorIsEmpty() {
    return String(editor.getText() || "").trim() === "";
  }

  function addNotice(badge, text, colorFn = cDim) {
    finalizeMarkdown();
    transcriptContainer.addChild(new NoticeBlock(badge, text, colorFn));
    tui.requestRender();
  }

  // Send the guidance with its newlines and indentation intact.
  function steer(text, cancel = false) {
    if (!text.trim()) {
      addNotice(cCyan("[steer]"), "/steer <text> 发送引导 · /steer --cancel <text> 立即中断 · /steer mode 查看输入模式");
      return;
    }
    sendJson(cancel ? { type: "steer", text, cancel: true } : { type: "steer", text });
  }

  function steerSlash(line) {
    const text = steerArgument(line);
    if (/^\s*mode(?:\s|$)/i.test(text)) {
      sendJson({ type: "slash", line });
      return;
    }
    const flag = /^\s*--cancel(?:\r?\n|[ \t]|$)/.exec(text);
    steer(flag ? text.slice(flag[0].length) : text, Boolean(flag));
  }

  function popQueued() {
    sendJson({ type: "pop_queued" });
  }

  // ── Global keyboard shortcuts ────────────────────────────────────────────
  tui.addInputListener((data) => {
    if (state.disconnected) {
      if ((matchesKey(data, "enter") && !matchesKey(data, "ctrl+j"))
        || matchesKey(data, "q") || matchesKey(data, "ctrl+c")) {
        requestQuit();
      }
      return { consume: true };
    }

    if (!activeOverlayHandle && (matchesKey(data, "ctrl+g") || matchesKey(data, "alt+a"))) {
      openApprovePicker();
      return { consume: true };
    }

    if (matchesKey(data, "ctrl+o")) {
      cycleToolDetails();
      return { consume: true };
    }

    if (!activeOverlayHandle && !editorAutocompleteOpen()) {
      if (matchesKey(data, "shift+tab")) {
        const next = currentBusySubmitMode(state) === "steer" ? "queue" : "steer";
        state.busySubmitMode = next;
        tui.requestRender();
        sendJson({ type: "set_busy_submit_mode", mode: next });
        return { consume: true };
      }
      const enter = isSubmitEnter(data);
      const altEnter = matchesKey(data, "alt+enter");
      if (enter || altEnter) {
        const raw = editorFullText();
        if (enter && (STEER_COMMAND.test(raw) || QUEUE_ADD_COMMAND.test(raw))) {
          editor.setText("");
          editor.onSubmit(raw);
          tui.requestRender();
          return { consume: true };
        }
        if (state.busy && (altEnter || currentBusySubmitMode(state) === "steer") && !editorIsEmpty()) {
          const text = raw.trim();
          if (!isRegisteredSlashCommand(text)) {
            editor.setText("");
            editor.addToHistory(text);
            steer(raw);
            tui.requestRender();
            return { consume: true };
          }
          if (altEnter) {
            addNotice(cCyan("[steer]"), "斜杠命令请直接按 Enter 执行。");
            return { consume: true };
          }
        }
      }
    }

    // Up in an empty editor takes the newest queued prompt back for editing.
    if (!activeOverlayHandle && state.queuedItems.length > 0) {
      if (matchesKey(data, "alt+up") || (matchesKey(data, "up") && editorIsEmpty() && !editorAutocompleteOpen())) {
        popQueued();
        return { consume: true };
      }
    }

    if (!activeOverlayHandle && (matchesKey(data, "ctrl+v") || matchesKey(data, "alt+v"))) {
      sendJson({ type: "paste_image" });
      return { consume: true };
    }

    // Ctrl+D on empty editor (no overlay) exits cleanly
    if (matchesKey(data, "ctrl+d") && !activeOverlayHandle && editor.getText().trim() === "") {
      requestQuit();
      return { consume: true };
    }

    // Esc cancels active turn when idle overlay & no text autocomplete
    if (
      matchesKey(data, "escape") &&
      !activeOverlayHandle &&
      !editor.capturesViewportInput &&
      state.busy
    ) {
      sendJson({ type: "cancel" });
      return { consume: true };
    }

    // Smart Ctrl+C: close overlay -> clear non-empty editor -> cancel busy turn -> double-tap quit
    if (matchesKey(data, "ctrl+c")) {
      if (activeOverlayHandle) {
        closeOverlay();
        return { consume: true };
      }
      if (editor.getText().length > 0) {
        editor.setText("");
        tui.requestRender();
        return { consume: true };
      }
      if (state.busy) {
        sendJson({ type: "cancel" });
        return { consume: true };
      }
      if (state.ctrlCHint) {
        requestQuit();
        return { consume: true };
      }
      state.ctrlCHint = true;
      tui.requestRender();
      if (state.ctrlCTimer) clearTimeout(state.ctrlCTimer);
      state.ctrlCTimer = setTimeout(() => {
        state.ctrlCHint = false;
        tui.requestRender();
      }, 2000);
      return { consume: true };
    }

    return undefined;
  });

  // ── Editor submit handler ────────────────────────────────────────────────
  editor.onSubmit = (rawText) => {
    if (state.disconnected) return;
    const raw = String(rawText || "");
    const text = raw.trim();
    if (!text) return;
    editor.addToHistory(text);

    if (text.startsWith("/")) {
      const [cmdRaw, ...restParts] = text.split(/\s+/);
      const cmd = cmdRaw.toLowerCase();
      const arg = restParts.join(" ").trim();
      if (cmd === "/quit" || cmd === "/exit") {
        requestQuit();
        return;
      }
      if (cmd === "/tools") {
        const mode = arg.toLowerCase();
        if (!mode) cycleToolDetails();
        else if (mode === "last") showLastTool();
        else if (TOOL_DETAIL_MODES.includes(mode)) setToolDetailMode(mode);
        else addNotice(cCyan("[tools]"), "用法：/tools [last|off|latest|all]");
        return;
      }
      if (cmd === "/queue" && !arg) {
        openQueuePicker();
        return;
      }
      if (cmd === "/queue" && QUEUE_ADD_COMMAND.test(raw)) {
        sendJson({ type: "prompt", text: raw });
        return;
      }
      if (cmd === "/model" && !arg) {
        openModelPicker();
        return;
      }
      if (cmd === "/effort" && !arg) {
        openEffortPicker();
        return;
      }
      if (cmd === "/approve" && !arg) {
        openApprovePicker();
        return;
      }
      // "/approve last" and "/approval dismiss last" name the challenge shown as the newest now, as Enter is
      // pressed: its ID is sent, never the word, so one that arrives while the command waits is not the one granted
      const last = /^(?:(dismiss)\s+)?last$/i.exec(arg);
      if (last && (cmd === "/approve" || (cmd === "/approval" && last[1]))) {
        const dismiss = Boolean(last[1]);
        const newest = newestChallenge(state.snapshot?.challenges);
        if (!newest) {
          addNotice(cCyan(dismiss ? "[approval]" : "[approve]"), dismiss
            ? `当前没有显示中的拒绝挑战，未忽略任何挑战（用法：${cmd} dismiss <id>）`
            : "当前没有显示中的拒绝挑战，未放行任何调用（用法：/approve <id>）");
          return;
        }
        sendJson({ type: "slash", line: `${cmd} ${dismiss ? "dismiss " : ""}${newest.challenge}` });
        return;
      }
      if (cmd === "/steer") {
        steerSlash(raw);
        return;
      }
      if (cmd === "/resume" && !arg) {
        if (!state.connected) {
          transcriptContainer.addChild(new NoticeBlock(cBoldYellow("[resume]"), "协调席仍在连接中，请稍候…", cYellow));
          tui.requestRender();
        } else if (!pendingResume) {
          pendingResume = true;
          refreshActivity();
          sendJson({ type: "list_sessions" });
        }
        return;
      }
      if (cmd === "/help") {
        transcriptContainer.addChild(
          new NoticeBlock(
            cBoldCyan("[help]"),
            [
              "快捷键：Enter 发送 · Shift+Enter / Ctrl+J 换行 · ↑↓ 历史 · Tab 补全 · Ctrl+O 工具详情 · Ctrl+G 批准 · Esc 取消轮次 · Ctrl+C 清空/取消/双击退出",
              "运行中：Enter 默认发送引导，Shift+Tab 切换引导/排队 · /queue add 追加到队尾 · 空输入框按 ↑ 撤回最新一条编辑",
              "剪贴板有图片时，按 Ctrl+V 插入图片路径。",
              "命令：",
              ...slashCommands.map(({ name, description, argumentHint, additionalArgumentHints = [] }) => {
                const usages = [argumentHint, ...additionalArgumentHints].map((hint) => `/${name}${hint ? ` ${hint}` : ""}`);
                return `${usages.join(" · ")} — ${description}`;
              }),
            ].join("\n"),
            cDim,
          ),
        );
        tui.requestRender();
        return;
      }
      sendJson({ type: "slash", line: text });
      return;
    }

    // the message enters the transcript on its own turn_start (origin "principal"), so the transcript keeps the
    // order the turns actually ran in; until then it waits in the queue panel
    sendJson({ type: "prompt", text });
    tui.requestRender();
  };

  function setQueuedItems(items) {
    state.queuedItems = Array.isArray(items)
      ? items.filter((item) => item && typeof item === "object").map((item) => ({
        id: item.id, preview: oneLine(item.preview ?? item.text ?? "", 200),
      }))
      : [];
  }

  function endBusy() {
    finalizeMarkdown();
    clearForegroundHelpers();
    state.busy = false;
    state.busySince = 0;
    activeThoughtSnippet = "";
    activeToolLabel = "";
    refreshActivity();
  }

  // A06: the host's snapshot is authoritative in both directions. busy=true (a turn, /compact, /clear, a resume
  // holding the coordinator) shows the loader and lets Esc / Ctrl+C send cancel even without a turn_start;
  // busy=false clears a busy state a lost turn_end left behind.
  function syncActivityFromSnapshot(snapshot) {
    syncHelpersFromSnapshot(snapshot?.active_helpers);
    if (snapshot?.busy && !state.busy) {
      state.busy = true;
      state.busySince = Date.now();
    } else if (snapshot?.busy === false && state.busy) {
      endBusy();
      return;
    }
    refreshActivity();
  }

  function updateSnapshot(snapshot) {
    if (!snapshot) return;
    state.snapshot = snapshot;
    state.busySubmitMode = snapshot.busy_submit_mode === "queue" ? "queue" : "steer";
  }

  // ── Incoming Host NDJSON event handler ───────────────────────────────────
  function handleHostMessage(rawMsg) {
    // cleaned here, once: no block below draws a string the host sent as it arrived
    const msg = cleanHostMessage(rawMsg);
    const t = String(msg.type || "");

    if (t === "boot") {
      if (msg.desk_name) state.deskName = msg.desk_name;
      if (msg.desk_root) state.deskRoot = msg.desk_root;
      if (Array.isArray(msg.lanes)) state.lanes = msg.lanes;
      if (msg.serve_summary) state.serveSummary = msg.serve_summary;
      refreshAutocomplete();
      showLoader("正在连接 Antigravity ACP 协调席…");
      tui.requestRender();
      return;
    }

    if (t === "init") {
      state.connected = true;
      if (msg.desk_name) state.deskName = msg.desk_name;
      if (msg.desk_root) state.deskRoot = msg.desk_root;
      if (Array.isArray(msg.lanes)) state.lanes = msg.lanes;
      updateSnapshot(msg.snapshot);
      if (msg.serve_summary) state.serveSummary = msg.serve_summary;
      if (Array.isArray(msg.models)) state.models = msg.models;
      if (Array.isArray(msg.efforts)) state.efforts = msg.efforts;
      refreshAutocomplete();
      hideLoader();
      syncActivityFromSnapshot(msg.snapshot);
      if (Array.isArray(msg.replayed_messages) && msg.replayed_messages.length > 0) {
        renderReplayedHistory(msg.replayed_messages, state.snapshot?.session_id, msg.title, { clearTranscript: false });
      }
      tui.requestRender();
      return;
    }

    if (t === "sessions_list" && pendingResume) {
      pendingResume = false;
      refreshActivity();
      openResumePicker(msg.sessions);
      return;
    }

    if (t === "session_resumed" || t === "session_handoff") {
      renderReplayedHistory(msg.replayed_messages, msg.to_session_id || msg.session_id, msg.title, {
        clearTranscript: true, handoffFrom: msg.from_session_id,
      });
      tui.requestRender();
      return;
    }

    if (t === "status") {
      updateSnapshot(msg.snapshot);
      // a desk renamed on the web page while this coordinator runs (the host follows settings.json live)
      const liveDeskName = typeof msg.desk_name === "string" && msg.desk_name.trim() ? msg.desk_name
        : (typeof msg.snapshot?.desk_name === "string" && msg.snapshot.desk_name.trim() ? msg.snapshot.desk_name : "");
      if (liveDeskName) state.deskName = liveDeskName;
      if (msg.serve_summary) state.serveSummary = msg.serve_summary;
      // A06: an empty list from the host means "none advertised": clear stale choices instead of keeping them
      if (Array.isArray(msg.models)) state.models = msg.models;
      if (Array.isArray(msg.efforts)) state.efforts = msg.efforts;
      if (typeof msg.queued_prompts === "number") state.queuedPrompts = msg.queued_prompts;
      if (Array.isArray(msg.queued_items)) setQueuedItems(msg.queued_items);
      // an older host reports only the count: zero still means the queue is empty
      else if (msg.queued_prompts === 0) setQueuedItems([]);
      syncActivityFromSnapshot(msg.snapshot);
      tui.requestRender();
      return;
    }

    if (t === "keepalive_update") {
      if (msg.keepalive && state.snapshot) {
        state.snapshot = { ...state.snapshot, keepalive: msg.keepalive };
        tui.requestRender();
      }
      return;
    }

    if (t === "queue_update") {
      state.queuedPrompts = Number(msg.count || 0);
      if (Array.isArray(msg.items)) setQueuedItems(msg.items);
      else if (state.queuedPrompts <= 0) setQueuedItems([]);
      tui.requestRender();
      return;
    }

    if (t === "steer_pending") {
      addNotice(cYellow("[引导已排队]"), "将在下一轮模型调用前送达，若本轮结束则自动作为下一轮执行。立即中断请用 /steer --cancel。");
      return;
    }

    if (t === "steer_dropped") {
      // A session change (clear, switch, handoff, respawn, reconnect) discarded steering that was never delivered.
      const texts = Array.isArray(msg.texts) ? msg.texts.map((x) => sanitizeTerminalText(String(x ?? ""))) : [];
      const count = Number(msg.count || texts.length || 0);
      const reason = msg.reason ? sanitizeTerminalText(String(msg.reason)) : "会话已更换";
      const head = `${count} 条引导未送达已丢弃（${reason}），如仍需要请重新发送。`;
      addNotice(cBoldYellow("[引导已丢弃]"), texts.length ? `${head}\n\n${texts.join("\n\n")}` : head, cYellow);
      return;
    }

    if (t === "steer_injected") {
      const texts = Array.isArray(msg.texts) ? msg.texts : [];
      addNotice(cBoldYellow("[引导已注入]"), texts.map(sanitizeTerminalText).join("\n\n"), cYellow);
      return;
    }

    if (t === "queue_popped") {
      // A queued prompt taken back for editing; an empty text means the queue was already empty.
      const text = String(msg.text || "");
      if (text) {
        if (editorIsEmpty()) editor.setText(text);
        else editor.insertTextAtCursor(text);
      }
      tui.requestRender();
      return;
    }

    if (t === "insert_text") {
      const text = String(msg.text || "");
      if (text) editor.insertTextAtCursor(text);
      tui.requestRender();
      return;
    }

    if (t === "inbox_received") {
      finalizeMarkdown();
      transcriptContainer.addChild(new InboxMessageBlock(msg.text || ""));
      tui.requestRender();
      return;
    }

    if (t === "turn_start") {
      turnSeq += 1;
      finalizeMarkdown();
      state.busy = true;
      state.busySince = Date.now();
      activeThoughtSnippet = "";
      activeToolLabel = "";
      clearForegroundHelpers();
      // only the principal's own prompts enter the transcript here, in the order their turns run
      // (inbox, system and keepalive turns never show as the principal's words)
      if (msg.origin === "principal" && typeof msg.text === "string" && msg.text.trim()) {
        transcriptContainer.addChild(new UserMessageBlock(msg.text));
      }
      showLoader(msg.origin === "hansa_untrusted" ? "处理收件箱事件…" : "思考中…");
      if (state.helperRuns.size) updateLoaderText();
      return;
    }

    if (t === "helper_started" || t === "helper_done") {
      if (t === "helper_started" && msg.role) helperRun(msg).background = Boolean(msg.background);
      if (t === "helper_done") state.helperRuns.delete(helperRunKey(msg));
      // Background results already arrive through the coordinator's inbox wakeup.
      refreshActivity();
      return;
    }

    if (t === "thought_chunk") {
      trackHelperEvent(t, msg);
      if (msg.role === "coordinator") {
        const chunk = String(msg.text || "");
        const lastNonEmpty = chunk
          .split("\n")
          .map((l) => l.trim())
          .filter(Boolean)
          .pop();
        if (lastNonEmpty) {
          activeThoughtSnippet = oneLine(lastNonEmpty, 72);
          updateLoaderText();
        }
      }
      return;
    }

    if (t === "text_chunk") {
      if (msg.role === "coordinator") {
        const chunk = String(msg.text || "");
        if (!chunk) return;
        activeToolLabel = "";
        activeThoughtSnippet = "";
        if (!activeMarkdown) {
          transcriptContainer.addChild(new Spacer(1));
          activeMarkdownBuf = chunk;
          activeMarkdown = new Markdown(activeMarkdownBuf, 1, 0, MARKDOWN_THEME);
          transcriptContainer.addChild(activeMarkdown);
        } else {
          activeMarkdownBuf += chunk;
          activeMarkdown.setText(activeMarkdownBuf);
        }
        updateLoaderText();
        tui.requestRender();
      }
      return;
    }

    if (t === "tool_call") {
      if (trackHelperEvent(t, msg)) return;
      // Finalize current markdown paragraph so chronological interleaving stays clear
      finalizeMarkdown();
      const previous = allToolBlocks.at(-1);
      const tb = new ToolCallBlock(msg, (block) => state.toolDetailMode === "all"
        || (state.toolDetailMode === "latest" && (block === allToolBlocks.at(-1) || block.failed)));
      const key = toolBlockKey(msg);
      if (key) toolBlocks.set(key, tb);
      allToolBlocks.push(tb);
      if (state.toolDetailMode === "latest") previous?.invalidate();
      transcriptContainer.addChild(tb);
      activeToolLabel = tb.name;
      if (state.busy) updateLoaderText();
      tui.requestRender();
      return;
    }

    if (t === "tool_call_update") {
      if (trackHelperEvent(t, msg)) return;
      const key = toolBlockKey(msg);
      const tb = key ? toolBlocks.get(key) : null;
      if (tb) {
        tb.update(msg);
      }
      if (TERMINAL_TOOL_STATUSES.includes(String(msg.status || ""))) {
        activeToolLabel = "";
        if (tb && tb.args.background !== true) clearFinishedForegroundHelper(helperToolRole(tb));
        if (state.busy) updateLoaderText();
      }
      tui.requestRender();
      return;
    }

    if (t === "turn_end") {
      // A06: a failed turn ends with turn_end too (its error field set); the failure itself is reported by the
      // caller's own system_log, so here it only ends the busy state, and for an account error (quota, sign-in,
      // billing; inbox turns included) says how to switch accounts
      endBusy();
      if (AUTH_ERROR_WHAT[msg.error_kind]) showAuthNotice(msg.error_kind);
      return;
    }

    if (t === "auth_notice") {
      showAuthNotice(msg.error_kind, msg.text);
      return;
    }

    if (t === "suspend_tty") {
      suspendTty();
      return;
    }

    if (t === "resume_tty") {
      resumeTty();
      return;
    }

    if (t === "approval_detail") {
      // only the confirmation still open for this very challenge takes the text
      if (pendingApprovalDetail && msg.id === pendingApprovalDetail.id) {
        pendingApprovalDetail.view.setDetail(msg.ok === true, String(msg.text ?? ""));
        // a text this view refuses to grant from: the footer offers no y
        if (pendingApprovalDetail.view.incomplete) pendingApprovalDetail.overlay.footerHint = "↑↓ PgUp/PgDn Home/End 滚动 · 不能在此放行 · Esc 关闭";
        tui.requestRender();
      }
      return;
    }

    let approvalNotice;
    if (t === "auto_approve_decision" && msg.decision === "deny") {
      approvalNotice = new NoticeBlock(
        cBoldRed("[自动拒绝]"),
        `${msg.tool_name || "tool"} (${msg.role}) · ${oneLine(msg.reason, 180)} · /approval`,
        cRed,
      );
    } else if (t === "approval_challenge") {
      const id = msg.tool_call_id;
      approvalNotice = new NoticeBlock(
        cBoldYellow("[拒绝挑战]"),
        `${msg.tool_name} (${msg.risk}) · ID ${id} · /approval ${id} 查看 · /approve ${id} 允许重试一次`,
        cYellow,
      );
    } else if (t === "approval_alert" && msg.kind === "spend_not_saved") {  // review goes on: not a fallback
      approvalNotice = new NoticeBlock(cBoldYellow("[自动审查]"), `${msg.message} · /autoreview 查看状态`, cYellow);
    } else if (t === "approval_alert") {
      approvalNotice = new NoticeBlock(
        cBoldYellow("[仅限第 0 层]"),
        `${msg.message} · /autoreview 查看状态 · 需要协助时使用 hansa ask`,
        cYellow,
      );
    } else if (t === "approval_lockdown") {
      const ids = msg.challenge_ids || [];
      const challenges = ids.length ? ` · 挑战 ID ${ids.join(", ")}` : "";
      approvalNotice = new NoticeBlock(
        cBoldRed("[自动批准已锁定]"),
        `${msg.role} (${msg.session_id}) · ${msg.reason}${challenges} · 第 0 层继续运行 · /approval · /autoreview · hansa ask`,
        cRed,
      );
    }
    if (approvalNotice) {
      finalizeMarkdown();
      transcriptContainer.addChild(approvalNotice);
      tui.requestRender();
      return;
    }

    if (t === "command_result") {
      finalizeMarkdown();
      transcriptContainer.addChild(new NoticeBlock(cCyan("·"), msg.text || "", cDim));
      tui.requestRender();
      return;
    }

    if (t === "system_log") {
      finalizeMarkdown();
      const lvl = msg.level || "info";
      const badge = lvl === "error" ? cBoldRed("[error]") : lvl === "warn" ? cBoldYellow("[hansa]") : cGray("[hansa]");
      const fn = lvl === "error" ? cRed : lvl === "warn" ? cYellow : cDim;
      transcriptContainer.addChild(new NoticeBlock(badge, msg.text || "", fn));
      tui.requestRender();
      return;
    }

    if (t === "stall_warning") {
      trackHelperEvent(t, msg);
      finalizeMarkdown();
      const extra = msg.last_upstream_error ? ` | 上游错误: ${msg.last_upstream_error}` : "";
      transcriptContainer.addChild(
        new NoticeBlock(
          cBoldYellow("[stall]"),
          `${msg.role} 等待模型静默 ${msg.elapsed_sec}s（ctx ${fmtTokens(msg.context_used)}；可按 Esc 取消或 /compact）${extra}`,
          cYellow,
        ),
      );
      tui.requestRender();
      return;
    }

    if (t === "stall_timeout") {
      finalizeMarkdown();
      transcriptContainer.addChild(
        new NoticeBlock(
          cBoldRed("[stall:abort]"),
          `${msg.role} 静默超时（${msg.elapsed_sec}s），正在取消本轮…`,
          cRed,
        ),
      );
      tui.requestRender();
      return;
    }

    if (t === "upstream_error") {
      finalizeMarkdown();
      transcriptContainer.addChild(
        new NoticeBlock(
          cBoldYellow("[upstream]"),
          `agy 上游隐藏重试错误（${msg.role}, ctx ${fmtTokens(msg.context_used)}）: ${msg.message || ""}`,
          cYellow,
        ),
      );
      tui.requestRender();
      return;
    }

    if (t === "shutdown") {
      gracefulShutdown = true;
      requestQuit();
    }
  }

  function holdDisconnected(reason) {
    if (gracefulShutdown || exiting || state.disconnected) return;
    state.disconnected = true;
    state.connected = false;
    state.busy = false;
    if (state.ctrlCTimer) clearTimeout(state.ctrlCTimer);
    state.ctrlCHint = false;
    closeOverlay();
    hideLoader();
    tui.setFocus(null);
    addNotice(cBoldRed("[disconnected]"), [
      reason,
      "恢复会话或重新启动：",
      "hansa coordinator --continue",
      "hansa up",
      "按 Enter、q 或 Ctrl+C 退出。",
    ].join("\n"), cYellow);
    resumeTty();
  }

  // ── Start TUI & connect AF_UNIX NDJSON socket ────────────────────────────
  tui.start();
  showLoader("正在连接 Antigravity ACP 协调席…");

  let lineBuf = "";
  sock = net.createConnection(socketPath);
  sock.setEncoding("utf8");
  // F-01: the first frame authenticates this connection; the host serves nothing before it
  sendJson({ type: "auth", token: bridgeToken });
  bridgeToken = "";
  sock.on("data", (chunk) => {
    lineBuf += chunk;
    let idx;
    while (!exiting && !state.disconnected && (idx = lineBuf.indexOf("\n")) !== -1) {
      const line = lineBuf.slice(0, idx).trim();
      lineBuf = lineBuf.slice(idx + 1);
      if (!line) continue;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        continue; // Ignore malformed frame
      }
      if (!msg || typeof msg !== "object") continue;
      // A06: a handler error is shown, never mistaken for (and swallowed as) malformed JSON
      try {
        handleHostMessage(msg);
      } catch (err) {
        try {
          transcriptContainer.addChild(
            new NoticeBlock(cBoldRed("[frontend]"), `处理 ${String(msg.type || "?")} 事件出错：${String(err?.message || err)}`, cRed),
          );
          tui.requestRender();
        } catch {
          // rendering itself failed; nothing more to show
        }
      }
    }
  });
  sock.on("end", () => holdDisconnected("协调席连接已关闭。"));
  sock.on("error", (err) => holdDisconnected(oneLine(err?.message || err, 200) || "协调席连接出错。"));

  process.on("SIGTERM", () => requestQuit());
  // during /login a Ctrl+C is the sign-in's to handle (it ends with a non-zero code), never a reason to quit
  process.on("SIGINT", () => {
    if (!ttySuspended) requestQuit();
  });
}

export {
  APPROVE_PICKER_MAX_HEIGHT_PCT,
  AUTH_ERROR_WHAT,
  FRAME_CHROME_ROWS,
  ApprovalConfirmView,
  ArgumentAwareAutocompleteProvider,
  ChallengeSelectList,
  FooterBar,
  FramedOverlay,
  HeaderBanner,
  InboxMessageBlock,
  InputHintLine,
  NoticeBlock,
  PendingQueueBlock,
  QUEUE_PANEL_HINT,
  RuleLine,
  TOOL_OUTPUT_LINES_EXPANDED,
  ToolCallBlock,
  UserMessageBlock,
  authErrorNotice,
  clampLines,
  cleanHostMessage,
  cleanHostText,
  diffColorFn,
  diffLineColor,
  steerArgument,
  formatHelperProgress,
  helperToolRole,
  looksLikeDiff,
  newestChallenge,
  sanitizeApprovalText,
  sanitizeTerminalText,
  toolBlockKey,
};

main();
