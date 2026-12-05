#!/usr/bin/env node
/**
 * Hansa Antigravity ACP Coordinator Frontend built on `@earendil-works/pi-tui` (MIT).
 *
 * Uses native main-screen differential rendering (`TuiMainScreen`) with hardware cursor
 * positioning so tmux scrollback, mouse selection/copy, and CJK IME candidate windows all
 * behave natively. Communicates with Python `AntigravityCoordinatorHost` via NDJSON over a
 * private 0600 AF_UNIX socket.
 */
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
const cBoldGreen = sgr("1;32");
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

// ── CLI arg parsing ─────────────────────────────────────────────────────────
function parseArgs(argv) {
  let socketPath = "";
  for (let i = 2; i < argv.length; i++) {
    if (argv[i] === "--socket" && i + 1 < argv.length) {
      socketPath = argv[++i];
    }
  }
  if (!socketPath) {
    process.stderr.write("hansa-pi-tui: missing --socket PATH\n");
    process.exit(2);
  }
  return { socketPath };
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

function oneLine(str, maxLen = 140) {
  const clean = String(str || "").replace(/\s+/g, " ").trim();
  if (clean.length <= maxLen) return clean;
  return clean.slice(0, maxLen - 1) + "…";
}

function formatArgsPreview(args) {
  if (!args || typeof args !== "object" || Object.keys(args).length === 0) return "";
  if (typeof args.command === "string") return oneLine(args.command, 140);
  if (typeof args.CommandLine === "string") return oneLine(args.CommandLine, 140);
  if (typeof args.path === "string") return oneLine(args.path, 120);
  if (typeof args.Path === "string") return oneLine(args.Path, 120);
  if (typeof args.query === "string") return oneLine(args.query, 120);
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
    return [this.colorFn("─".repeat(Math.max(1, width)))];
  }
}

class HeaderBanner {
  constructor(state) {
    this.state = state;
  }
  invalidate() {}
  render(width) {
    const innerW = Math.max(20, width - 2);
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
        `   ${cGray("Enter 发送 · Shift+Enter / Ctrl+J 换行 · ↑↓ 历史 · / 命令 · @ 文件 · Ctrl+O 展开工具 · Esc 取消")}`,
        width,
      ),
    );
    lines.push(cGray("─".repeat(Math.max(1, innerW + 2))));
    return lines;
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
    const innerW = Math.max(10, width - 4);
    const wrapped = wrapTextWithAnsi(this.text, innerW);
    const out = [""];
    wrapped.forEach((line, idx) => {
      const prefix = idx === 0 ? cBoldCyan("❯ ") : "  ";
      out.push(` ${prefix}${cBold(line)}`);
    });
    this._cache = out;
    this._cacheW = width;
    return out;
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
    const innerW = Math.max(12, width - 5);
    const out = ["", truncateToWidth(` ${cBoldYellow("⚡ hansa inbox")} ${cGray("(后台自动唤醒)")}`, width)];
    for (const rawLine of this.text.split("\n")) {
      const wrapped = wrapTextWithAnsi(rawLine, innerW);
      for (const w of wrapped) {
        out.push(` ${cYellow("│")} ${cDim(w)}`);
      }
    }
    this._cache = out;
    this._cacheW = width;
    return out;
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
    if (["completed", "failed", "cancelled"].includes(this.status) && this.endedAt === null) {
      this.endedAt = Date.now();
    }
    this.invalidate();
  }
  invalidate() {
    this._cache = null;
  }
  render(width) {
    const expanded = Boolean(this.isExpandedFn());
    if (this._cache && this._cacheW === width && this._cacheExpanded === expanded) {
      return this._cache;
    }
    const isHelper = this.role !== "coordinator";
    let icon;
    if (this.status === "completed") icon = cGreen("✓");
    else if (this.status === "failed") icon = cRed("✗");
    else if (this.status === "cancelled") icon = cYellow("⊘");
    else icon = cCyan("⟳");

    const roleTag = isHelper ? `${cMagenta(`[${this.role}]`)} ` : "";
    const argHint =
      this.title && this.title !== this.name ? oneLine(this.title, 120) : formatArgsPreview(this.args);
    const dur = this.endedAt !== null ? ` ${cGray(fmtElapsed(this.endedAt - this.startedAt))}` : "";

    let summary = `  ${icon} ${roleTag}${cDim(this.name)}`;
    if (argHint) summary += ` ${cGray(argHint)}`;
    summary += dur;
    if (!expanded && this.status === "failed" && this.outputPreview) {
      summary += ` ${cRed("— " + oneLine(this.outputPreview, 80))}`;
    }

    const lines = [truncateToWidth(summary, width)];
    if (expanded) {
      const innerW = Math.max(12, width - 6);
      const argKeys = Object.keys(this.args || {});
      if (argKeys.length > 0) {
        let argJson = "";
        try {
          argJson = JSON.stringify(this.args, null, 2);
        } catch {
          argJson = String(this.args);
        }
        const argLines = argJson.split("\n").slice(0, 8);
        for (const al of argLines) {
          for (const w of wrapTextWithAnsi(al, innerW)) {
            lines.push(`    ${cGray("│")} ${cGray(w)}`);
          }
        }
        if (argJson.split("\n").length > 8) {
          lines.push(`    ${cGray("│ …")}`);
        }
      }
      if (this.outputPreview) {
        const outLines = this.outputPreview.trim().split("\n").slice(0, 10);
        for (const ol of outLines) {
          for (const w of wrapTextWithAnsi(ol, innerW)) {
            lines.push(`    ${cGray("┆")} ${this.status === "failed" ? cRed(w) : cDim(w)}`);
          }
        }
      }
    }
    this._cache = lines;
    this._cacheW = width;
    this._cacheExpanded = expanded;
    return lines;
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
    const innerW = Math.max(12, width - 4);
    const out = [];
    const lines = this.text.split("\n");
    lines.forEach((line, idx) => {
      const prefix = idx === 0 && this.badge ? `${this.badge} ` : "  ";
      const wrapped = wrapTextWithAnsi(line, Math.max(10, innerW - visibleWidth(prefix)));
      wrapped.forEach((w, j) => {
        out.push(` ${j === 0 ? prefix : "  "}${this.colorFn(w)}`);
      });
    });
    this._cache = out;
    this._cacheW = width;
    return out;
  }
}

class FooterBar {
  constructor(state) {
    this.state = state;
  }
  invalidate() {}
  render(width) {
    const snap = this.state.snapshot || {};
    const serve = this.state.serveSummary || {};
    const deskLabel = serve.desk || this.state.deskName || "desk";

    // Line 1 left: desk + live serve counters + model/effort
    const countParts = [];
    for (const [key, lbl, fn] of [
      ["running", "run", cBoldCyan],
      ["review", "rev", cBoldYellow],
      ["releases", "rel", cBoldMagenta],
      ["asks", "ask", cBoldRed],
    ]) {
      const v = serve[key];
      if (typeof v === "number" && v > 0) countParts.push(fn(`${lbl}:${v}`));
    }
    if (typeof serve.at === "number" && Date.now() / 1000 - serve.at > 120) {
      countParts.push(cRed("serve:stale"));
    }
    const dot = this.state.connected ? (this.state.busy ? cYellow("●") : cGreen("●")) : cGray("○");
    const modelPart = snap.model
      ? `${cBold(snap.model)} ${cDim(`(${snap.thought_level || "default"})`)}`
      : cDim("connecting…");
    let left1 = ` ${dot} ${cBold(deskLabel)}`;
    if (countParts.length) left1 += ` ${cGray("·")} ${countParts.join(" ")}`;
    left1 += ` ${cGray("·")} ${modelPart}`;

    // Line 1 right: context budget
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
    const right1 = `${ctxText} `;

    const wL1 = visibleWidth(left1);
    const wR1 = visibleWidth(right1);
    let line1;
    if (wL1 + wR1 + 2 <= width) {
      line1 = left1 + " ".repeat(width - wL1 - wR1) + right1;
    } else {
      line1 = truncateToWidth(`${left1}  ${right1}`, width);
    }

    // Line 2: auto-approve counters, active helpers, stall warning, tool toggle state, ctrl-c hint
    const aa = snap.auto_approve || {};
    const allowN =
      Number(aa.tier0_allow || 0) + Number(aa.tier1_cache_hit || 0) + Number(aa.tier2_allow || 0);
    const denyN = Number(aa.tier0_deny || 0) + Number(aa.tier2_deny || 0);
    const askN = Number(aa.tier0_ask || 0) + Number(aa.circuit_breaker_trips || 0);
    const chN = Array.isArray(snap.challenges) ? snap.challenges.length : 0;
    const helpers = Array.isArray(snap.active_helpers) ? snap.active_helpers : [];
    const stall = snap.stall || {};

    const parts2 = [
      cGray(
        `auto A:${allowN} D:${denyN} Q:${askN}` + (chN > 0 ? ` ch:${chN}` : ""),
      ),
    ];
    const ka = snap.keepalive;
    if (ka && typeof ka === "object") {
      if (ka.state === "pinging") {
        parts2.push(cCyan("cache:ping…"));
      } else if (ka.state === "active") {
        const sec = ka.next_ping_in_sec != null ? Math.max(0, Math.round(Number(ka.next_ping_in_sec))) : null;
        const cd = sec != null ? `${Math.floor(sec / 60)}m${String(sec % 60).padStart(2, "0")}s` : "on";
        const hits = Number(ka.cache_hits || 0);
        const wMark = ka.workers_extending ? "+w" : "";
        parts2.push(cCyan(`cache:${cd}${hits > 0 ? `(${hits}✓)` : ""}${wMark}`));
      } else if (ka.state === "paused") {
        parts2.push(cGray(`cache:暂停(${ka.paused_reason || "idle"})`));
      } else if (ka.state === "standby") {
        parts2.push(cGray("cache:待机"));
      } else if (ka.state === "off") {
        parts2.push(cGray("cache:关"));
      }
    }
    if (helpers.length > 0) {
      parts2.push(cMagenta(`helpers:${helpers.map((h) => h.role).join(",")}`));
    }
    if (stall.stalled) {
      parts2.push(cBoldYellow(`[STALL ${Math.round(Number(stall.elapsed_sec || 0))}s]`));
    }
    if (this.state.showToolDetails) {
      parts2.push(cCyan("工具详情:开"));
    }
    if (this.state.queuedPrompts > 0) {
      parts2.push(cYellow(`排队:${this.state.queuedPrompts}`));
    }
    const left2 = `   ${parts2.join(cGray(" · "))}`;
    const right2 = this.state.ctrlCHint
      ? `${cYellow("再按一次 Ctrl+C 退出")} `
      : `${cGray("Ctrl+O 工具 · /model · /approval · /quit")} `;

    const wL2 = visibleWidth(left2);
    const wR2 = visibleWidth(right2);
    let line2;
    if (wL2 + wR2 + 2 <= width) {
      line2 = left2 + " ".repeat(width - wL2 - wR2) + right2;
    } else {
      line2 = truncateToWidth(left2, width);
    }

    return [line1, line2];
  }
}

class FramedOverlay {
  constructor({ title, subtitle = "", bodyLines = [], list, borderColorFn = cCyan, footerHint = "" }) {
    this.title = title;
    this.subtitle = subtitle;
    this.bodyLines = bodyLines;
    this.list = list;
    this.borderColorFn = borderColorFn;
    this.footerHint = footerHint;
    this.onKey = null;
  }
  invalidate() {
    this.list?.invalidate();
  }
  handleInput(data) {
    if (this.onKey && this.onKey(data) === true) return;
    this.list?.handleInput(data);
  }
  render(width) {
    const w = Math.max(24, width);
    const inner = w - 4;
    const b = this.borderColorFn;
    const out = [];
    const titleStr = ` ${this.title} `;
    const titleW = visibleWidth(titleStr);
    const topFill = Math.max(1, w - 3 - titleW);
    out.push(b("╭─") + cBold(titleStr) + b("─".repeat(topFill) + "╮"));

    const pushRow = (content) => {
      const clipped = truncateToWidth(content, inner);
      const pad = Math.max(0, inner - visibleWidth(clipped));
      out.push(`${b("│")} ${clipped}${" ".repeat(pad)} ${b("│")}`);
    };

    if (this.subtitle) {
      pushRow(cDim(this.subtitle));
    }
    for (const raw of this.bodyLines) {
      for (const wrapped of wrapTextWithAnsi(raw, inner)) {
        pushRow(wrapped);
      }
    }
    if (this.bodyLines.length > 0 && this.list) {
      out.push(b("├" + "─".repeat(w - 2) + "┤"));
    }
    if (this.list) {
      for (const line of this.list.render(inner)) {
        pushRow(line);
      }
    }
    if (this.footerHint) {
      out.push(b("├" + "─".repeat(w - 2) + "┤"));
      pushRow(cGray(this.footerHint));
    }
    out.push(b("╰" + "─".repeat(w - 2) + "╯"));
    return out;
  }
}

// ── Main application ────────────────────────────────────────────────────────
function main() {
  const { socketPath } = parseArgs(process.argv);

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
    busy: false,
    busySince: 0,
    queuedPrompts: 0,
    showToolDetails: false,
    ctrlCHint: false,
    ctrlCTimer: null,
  };

  const terminal = new ProcessTerminal();
  const tui = new TuiMainScreen(terminal, true);
  tui.setClearOnShrink(true);

  const headerBanner = new HeaderBanner(state);
  const transcriptContainer = new Container();
  const activityContainer = new Container();
  const editor = new Editor(tui, EDITOR_THEME, { paddingX: 1, autocompleteMaxVisible: 8 });
  const footerBar = new FooterBar(state);

  tui.addChild(headerBanner);
  tui.addChild(transcriptContainer);
  tui.addChild(new Spacer(1));
  tui.addChild(activityContainer);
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

  // Overlays & permission queue
  let activeOverlayHandle = null;
  let activeOverlayKind = "";
  const permQueue = [];

  // Socket connection to Python Host
  let sock = null;
  let exiting = false;

  function sendJson(obj) {
    if (!sock || sock.destroyed) return;
    try {
      sock.write(JSON.stringify(obj) + "\n");
    } catch {
      // Ignore broken pipe during teardown
    }
  }

  function refreshAutocomplete() {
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
      { name: "approval", description: "查看自动批准状态与待确认挑战" },
      {
        name: "approve",
        description: "一次性放行指定被拒绝的调用",
        argumentHint: "<tool_call_id>",
        getArgumentCompletions: (prefix) => {
          const chs = state.snapshot?.challenges || [];
          const items = chs.map((c) => ({
            value: c.tool_call_id,
            label: c.tool_call_id,
            description: `${c.tool_name} (${c.risk})`,
          }));
          if (!prefix) return items;
          return items.filter((i) => i.value.startsWith(prefix));
        },
      },
      { name: "compact", description: "保存项目记忆并压缩上下文" },
      { name: "clear", description: "保存项目记忆并开启全新会话" },
      {
        name: "keepalive",
        description: "管理 5 分钟上下文缓存保活（on/off/30m/1h/now）",
        argumentHint: "[on|off|status|30m|1h|now]",
        getArgumentCompletions: (prefix) => {
          const items = [
            { value: "status", label: "status", description: "查看保活状态与命中统计" },
            { value: "on", label: "on", description: "开启保活并刷新空闲计时" },
            { value: "off", label: "off", description: "关闭本次会话缓存保活" },
            { value: "30m", label: "30m", description: "保活最长空闲 30 分钟" },
            { value: "60m", label: "60m", description: "保活最长空闲 60 分钟" },
            { value: "2h", label: "2h", description: "保活最长空闲 2 小时" },
            { value: "now", label: "now", description: "立即执行一次静默保活探测" },
          ];
          if (!prefix) return items;
          return items.filter((i) => i.value.startsWith(prefix.toLowerCase()));
        },
      },
      { name: "status", description: "查看工作台与自动批准详细状态" },
      { name: "tools", description: "展开或折叠全部工具调用详情 (Ctrl+O)" },
      { name: "cancel", description: "取消当前正在进行的轮次 (Esc)" },
      { name: "help", description: "显示快捷键与斜杠命令说明" },
      { name: "quit", description: "安全退出协调席 TUI" },
    ];
    editor.setAutocompleteProvider(
      new CombinedAutocompleteProvider(slashCommands, state.deskRoot || process.cwd()),
    );
  }
  refreshAutocomplete();

  function finalizeMarkdown() {
    activeMarkdown = null;
    activeMarkdownBuf = "";
  }

  function updateLoaderText() {
    if (!activeLoader) return;
    if (!state.connected) {
      activeLoader.setMessage("正在连接 Antigravity ACP 协调席…");
      return;
    }
    const elapsed = state.busySince ? Math.max(0, Math.floor((Date.now() - state.busySince) / 1000)) : 0;
    const parts = [];
    if (activeToolLabel) parts.push(`执行工具 · ${activeToolLabel}`);
    else if (activeThoughtSnippet) parts.push(`思考中 · ${activeThoughtSnippet}`);
    else parts.push("协调席运行中");
    if (elapsed > 0) parts.push(`${elapsed}s`);
    parts.push("Esc 取消");
    activeLoader.setMessage(parts.join(" · "));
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
    if (activeOverlayHandle) {
      activeOverlayHandle.hide();
      activeOverlayHandle = null;
      activeOverlayKind = "";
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
    activeOverlayKind = "picker";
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
    activeOverlayKind = "picker";
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "55%",
      minWidth: 38,
      maxHeight: "50%",
    });
  }

  function showNextPermissionOverlay() {
    if (activeOverlayKind === "permission" || permQueue.length === 0) return;
    if (activeOverlayHandle) closeOverlay();
    const req = permQueue[0];
    let argsStr = "";
    try {
      argsStr = JSON.stringify(req.args || {}, null, 2);
    } catch {
      argsStr = String(req.args || "");
    }
    const argLines = argsStr.split("\n").slice(0, 6);
    if (argsStr.split("\n").length > 6) argLines.push("…");
    const bodyLines = [
      `${cBold("角色:")} ${req.role}   ${cBold("工具:")} ${cYellow(req.tool_name)}`,
      ...(req.title && req.title !== req.tool_name ? [`${cBold("标题:")} ${oneLine(req.title, 120)}`] : []),
      ...argLines.map((l) => cDim(l)),
    ];

    const resolvePerm = (allow) => {
      permQueue.shift();
      closeOverlay();
      const allowOpt = (req.options || []).find(
        (o) => String(o.kind || "").includes("allow") || o.optionId === "allow",
      );
      sendJson({
        type: "permission_response",
        req_id: req.req_id,
        allow,
        option_id: allow ? allowOpt?.optionId || "allow" : "",
      });
      transcriptContainer.addChild(
        new NoticeBlock(
          allow ? cBoldGreen("[批准]") : cBoldRed("[拒绝]"),
          `${req.role} · ${req.tool_name}${req.title ? ` (${oneLine(req.title, 80)})` : ""}`,
          allow ? cGreen : cRed,
        ),
      );
      tui.requestRender();
      if (permQueue.length > 0) showNextPermissionOverlay();
    };

    const items = [
      { value: "allow", label: "允许本次 (y)", description: "仅本次工具调用放行" },
      { value: "deny", label: "拒绝 (n)", description: "阻止本次调用" },
    ];
    const list = new SelectList(items, 2, SELECT_LIST_THEME);
    list.onSelect = (item) => resolvePerm(item.value === "allow");
    list.onCancel = () => resolvePerm(false);

    const overlay = new FramedOverlay({
      title: `需要人工确认 (${permQueue.length} 待处理)`,
      bodyLines,
      list,
      borderColorFn: cYellow,
      footerHint: "y 允许 · n / Esc 拒绝 · ↑↓ + Enter 选择",
    });
    overlay.onKey = (data) => {
      if (data === "y" || data === "Y" || data === "a" || data === "A") {
        resolvePerm(true);
        return true;
      }
      if (data === "n" || data === "N" || data === "d" || data === "D") {
        resolvePerm(false);
        return true;
      }
      return false;
    };
    activeOverlayKind = "permission";
    activeOverlayHandle = tui.showOverlay(overlay, {
      anchor: "center",
      width: "75%",
      minWidth: 50,
      maxHeight: "70%",
    });
  }

  function toggleToolDetails() {
    state.showToolDetails = !state.showToolDetails;
    for (const tb of allToolBlocks) tb.invalidate();
    tui.requestRender();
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

  // ── Global keyboard shortcuts ────────────────────────────────────────────
  tui.addInputListener((data) => {
    // Ctrl+O toggles tool call expansion everywhere (except inside permission dialog)
    if (matchesKey(data, "ctrl+o") && activeOverlayKind !== "permission") {
      toggleToolDetails();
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
        if (activeOverlayKind === "permission") {
          // Let permission overlay treat Ctrl+C as deny
          const cur = permQueue.shift();
          closeOverlay();
          if (cur) {
            sendJson({ type: "permission_response", req_id: cur.req_id, allow: false });
          }
          if (permQueue.length > 0) showNextPermissionOverlay();
        } else {
          closeOverlay();
        }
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
    const text = String(rawText || "").trim();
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
        toggleToolDetails();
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
      if (cmd === "/help") {
        transcriptContainer.addChild(
          new NoticeBlock(
            cBoldCyan("[help]"),
            [
              "快捷键：Enter 发送 · Shift+Enter / Ctrl+J 换行 · ↑↓ 历史 · Tab 补全 · Ctrl+O 展开/折叠工具 · Esc 取消轮次 · Ctrl+C 清空/取消/双击退出",
              "命令：/model [id] · /effort [low|medium|high|xhigh] · /keepalive [on|off|30m|1h|now] · /approval · /approve <id> · /compact · /clear · /status · /tools · /cancel · /quit",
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

    transcriptContainer.addChild(new UserMessageBlock(text));
    tui.requestRender();
    sendJson({ type: "prompt", text });
  };

  // ── Incoming Host NDJSON event handler ───────────────────────────────────
  function handleHostMessage(msg) {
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
      if (msg.snapshot) state.snapshot = msg.snapshot;
      if (msg.serve_summary) state.serveSummary = msg.serve_summary;
      if (Array.isArray(msg.models) && msg.models.length) state.models = msg.models;
      if (Array.isArray(msg.efforts) && msg.efforts.length) state.efforts = msg.efforts;
      refreshAutocomplete();
      hideLoader();
      tui.requestRender();
      return;
    }

    if (t === "status") {
      if (msg.snapshot) state.snapshot = msg.snapshot;
      if (msg.serve_summary) state.serveSummary = msg.serve_summary;
      if (Array.isArray(msg.models) && msg.models.length) state.models = msg.models;
      if (Array.isArray(msg.efforts) && msg.efforts.length) state.efforts = msg.efforts;
      if (typeof msg.queued_prompts === "number") state.queuedPrompts = msg.queued_prompts;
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
      finalizeMarkdown();
      state.busy = true;
      state.busySince = Date.now();
      activeThoughtSnippet = "";
      activeToolLabel = "";
      showLoader(msg.origin === "hansa_untrusted" ? "处理收件箱事件…" : "思考中…");
      return;
    }

    if (t === "thought_chunk") {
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
      // Finalize current markdown paragraph so chronological interleaving stays clear
      finalizeMarkdown();
      const tb = new ToolCallBlock(msg, () => state.showToolDetails);
      if (tb.toolCallId) toolBlocks.set(tb.toolCallId, tb);
      allToolBlocks.push(tb);
      transcriptContainer.addChild(tb);
      activeToolLabel = tb.role === "coordinator" ? tb.name : `${tb.role}:${tb.name}`;
      if (state.busy) updateLoaderText();
      tui.requestRender();
      return;
    }

    if (t === "tool_call_update") {
      const tcId = String(msg.tool_call_id || "");
      const tb = tcId ? toolBlocks.get(tcId) : null;
      if (tb) {
        tb.update(msg);
      }
      if (["completed", "failed", "cancelled"].includes(String(msg.status || ""))) {
        activeToolLabel = "";
        if (state.busy) updateLoaderText();
      }
      tui.requestRender();
      return;
    }

    if (t === "turn_end") {
      finalizeMarkdown();
      state.busy = false;
      state.busySince = 0;
      hideLoader();
      tui.requestRender();
      return;
    }

    if (t === "auto_approve_decision") {
      const dec = String(msg.decision || "");
      if (dec === "deny" || dec === "force_ask") {
        finalizeMarkdown();
        transcriptContainer.addChild(
          new NoticeBlock(
            dec === "deny" ? cBoldRed("[自动拒绝]") : cBoldYellow("[转人工确认]"),
            `${msg.tool_name || "tool"} — ${msg.reason || ""}`,
            dec === "deny" ? cRed : cYellow,
          ),
        );
        tui.requestRender();
      }
      return;
    }

    if (t === "challenge") {
      const ch = msg.challenge || {};
      finalizeMarkdown();
      transcriptContainer.addChild(
        new NoticeBlock(
          cBoldYellow("[拒绝挑战]"),
          `${ch.tool_name || "tool"} (${ch.risk || "risk"})：若确需放行一次，执行 /approve ${ch.tool_call_id || ""}`,
          cYellow,
        ),
      );
      tui.requestRender();
      return;
    }

    if (t === "permission_request") {
      permQueue.push(msg);
      showNextPermissionOverlay();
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
      requestQuit();
    }
  }

  // ── Start TUI & connect AF_UNIX NDJSON socket ────────────────────────────
  tui.start();
  showLoader("正在连接 Antigravity ACP 协调席…");

  let lineBuf = "";
  sock = net.createConnection(socketPath);
  sock.setEncoding("utf8");
  sock.on("data", (chunk) => {
    lineBuf += chunk;
    let idx;
    while ((idx = lineBuf.indexOf("\n")) !== -1) {
      const line = lineBuf.slice(0, idx).trim();
      lineBuf = lineBuf.slice(idx + 1);
      if (!line) continue;
      try {
        const msg = JSON.parse(line);
        if (msg && typeof msg === "object") handleHostMessage(msg);
      } catch {
        // Ignore malformed frame
      }
    }
  });
  sock.on("end", () => {
    if (!exiting) requestQuit();
  });
  sock.on("error", (err) => {
    if (!exiting) {
      transcriptContainer.addChild(new NoticeBlock(cBoldRed("[socket]"), String(err?.message || err), cRed));
      tui.requestRender();
      setTimeout(() => requestQuit(), 400);
    }
  });

  process.on("SIGTERM", () => requestQuit());
  process.on("SIGINT", () => requestQuit());
}

main();
