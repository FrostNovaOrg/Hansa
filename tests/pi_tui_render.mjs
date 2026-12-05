// Render and state checks for the pi-tui frontend (hansa/acp_host/pi_tui/main.mjs).
// usage: node --experimental-vm-modules pi_tui_render.mjs MAIN_MJS [PI_TUI_DIST_INDEX_JS]
// With the second argument the real @earendil-works/pi-tui width helpers are used; without it, stand-ins that
// measure the same way (ANSI escapes are zero-width, wide East Asian and emoji characters two columns).
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import vm from "node:vm";

const source = readFileSync(process.argv[2], "utf8");
const real = process.argv[3] ? await import(pathToFileURL(process.argv[3]).href) : null;

const ANSI = /\x1b\[[0-9;]*m/y;
function charWidth(ch) {
  const cp = ch.codePointAt(0);
  if (cp < 0x20) return 0;
  if (/\p{Emoji_Presentation}/u.test(ch)) return 2;
  if ((cp >= 0x1100 && cp <= 0x115f) || (cp >= 0x2e80 && cp <= 0xa4cf) || (cp >= 0xac00 && cp <= 0xd7a3)
    || (cp >= 0xf900 && cp <= 0xfaff) || (cp >= 0xfe30 && cp <= 0xfe4f) || (cp >= 0xff00 && cp <= 0xff60)
    || (cp >= 0xffe0 && cp <= 0xffe6) || (cp >= 0x20000 && cp <= 0x3fffd)) return 2;
  return 1;
}
function tokens(text) {
  const out = [];
  const s = String(text);
  let i = 0;
  while (i < s.length) {
    ANSI.lastIndex = i;
    const m = ANSI.exec(s);
    if (m) {
      out.push({ text: m[0], width: 0 });
      i += m[0].length;
      continue;
    }
    const ch = String.fromCodePoint(s.codePointAt(i));
    out.push({ text: ch, width: charWidth(ch) });
    i += ch.length;
  }
  return out;
}
const standIns = {
  visibleWidth: (text) => tokens(text).reduce((n, t) => n + t.width, 0),
  truncateToWidth(text, maxWidth, ellipsis = "...") {
    if (standIns.visibleWidth(text) <= maxWidth) return text;
    const room = Math.max(0, maxWidth - standIns.visibleWidth(ellipsis));
    let out = "";
    let w = 0;
    for (const t of tokens(text)) {
      if (w + t.width > room) break;
      out += t.text;
      w += t.width;
    }
    return out + "\x1b[0m" + (standIns.visibleWidth(ellipsis) <= maxWidth ? ellipsis : "");
  },
  wrapTextWithAnsi(text, width) {
    const lines = [];
    let cur = "";
    let w = 0;
    for (const t of tokens(text)) {
      if (t.width && w + t.width > Math.max(1, width)) {
        lines.push(cur);
        cur = "";
        w = 0;
      }
      cur += t.text;
      w += t.width;
    }
    lines.push(cur);
    return lines;
  },
};
const { visibleWidth, truncateToWidth, wrapTextWithAnsi } = real || standIns;

class Container {
  children = [];
  addChild(component) { this.children.push(component); }
  clear() { this.children.length = 0; }
}
class Text {
  constructor(text) { this.text = text; }
  setText(text) { this.text = text; }
}
class Markdown extends Text {}

async function launch() {
  const sent = [];
  const socket = Object.assign(new EventEmitter(), {
    setEncoding() {},
    write(line) { sent.push(JSON.parse(line)); },
  });
  let screen;
  const signals = {};
  const imports = {
    "node:fs": { default: { readFileSync: () => "tok", unlinkSync() {} } },
    "node:net": { default: { createConnection: () => socket } },
    "node:process": {
      default: {
        argv: ["node", "main.mjs", "--socket", "s", "--token-file", "t"], cwd: () => "/desk",
        on(name, fn) { signals[name] = fn; },
      },
    },
    "@earendil-works/pi-tui": {
      Container, Markdown, Text, Spacer: class {}, ProcessTerminal: class {},
      CombinedAutocompleteProvider: class { constructor(commands) { this.commands = commands; } },
      Editor: class {
        getText() { return ""; }
        setText() {}
        addToHistory() {}
        setAutocompleteProvider(provider) { this.autocomplete = provider; }
      },
      Loader: class {
        constructor(_tui, _spinner, _messageColor, text) { this.text = text; }
        setMessage(text) { this.text = text; }
        stop() {}
      },
      SelectList: class {
        constructor(items) { this.items = items; }
        setSelectedIndex(index) { this.selectedIndex = index; }
      },
      TuiMainScreen: class extends Container {
        constructor() { super(); screen = this; }
        setClearOnShrink() {}
        setFocus(component) { this.focus = component; }
        requestRender() { this.renders = (this.renders || 0) + 1; }
        addInputListener(fn) { this.input = fn; }
        start() { this.starts = (this.starts || 0) + 1; }
        stop() { this.stops = (this.stops || 0) + 1; }
        showOverlay(overlay) {
          this.overlay = overlay;
          return { hide: () => { this.overlay = null; } };
        }
      },
      matchesKey: (data, key) => data === key,
      truncateToWidth, visibleWidth, wrapTextWithAnsi,
    },
  };
  const context = vm.createContext({ setInterval: () => 1, clearInterval() {}, setTimeout: () => 1, clearTimeout() {} });
  const entry = new vm.SourceTextModule(source, { context });
  await entry.link((specifier) => {
    const exports = imports[specifier];
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value);
    }, { context });
  });
  await entry.evaluate();
  const [, transcript, , activity, editor] = screen.children;
  return {
    mod: entry.namespace, screen, sent, editor, transcript, activity, signals,
    reply: (type, fields) => socket.emit("data", JSON.stringify({ type, ...fields }) + "\n"),
    raw: (chunk) => socket.emit("data", chunk),
  };
}

const ui = await launch();
const m = ui.mod;

// ── A14: nothing renders wider than the width it is given, down to 20-column panes ──
const longCjk = "协调席正在处理一个非常长的中文说明，包含很多很多的字符以测试换行与截断行为";
const state = {
  deskName: "a-very-long-desk-name-that-never-fits",
  deskRoot: "/Users/someone/work/a/really/deep/desk/root/path",
  lanes: [{ name: "a", providers: ["claude", "codex", "antigravity"] }, { name: "b", providers: [] }],
  snapshot: {
    model: "gemini-4-neon-extra-long-model-name", thought_level: "xhigh", context_used: 400000,
    auto_approve: { mode: "auto" }, active_helpers: [{ role: "reviewer" }], stall: { stalled: true, elapsed_sec: 99 },
    keepalive: { state: "active", next_ping_in_sec: 200, cache_hits: 3, workers_extending: true },
  },
  serveSummary: { running: 3, review: 2, releases: 1, asks: 4, at: 0 },
  connected: true, busy: true, showToolDetails: true, queuedPrompts: 5, ctrlCHint: true,
};
const list = { render: (w) => [`${"x".repeat(w + 30)}`, longCjk, ""], invalidate() {}, handleInput() {} };
const components = {
  HeaderBanner: new m.HeaderBanner(state),
  RuleLine: new m.RuleLine(),
  FooterBar: new m.FooterBar(state),
  NoticeBlock: new m.NoticeBlock("\x1b[1;31m[自动批准已锁定]\x1b[0m", `${longCjk}\nsecond line ${"y".repeat(60)}`),
  NoticeBlockPlain: new m.NoticeBlock("", longCjk),
  FramedOverlay: new m.FramedOverlay({
    title: "恢复协调席会话（一个很长的标题）", subtitle: longCjk, list, footerHint: "↑↓ 选择 · Enter 确认 · Esc 取消",
  }),
  FramedOverlayBare: new m.FramedOverlay({ title: "切换推理档位", list: null }),
  UserMessageBlock: new m.UserMessageBlock(`${longCjk} ${"z".repeat(80)}`),
  InboxMessageBlock: new m.InboxMessageBlock(`[hansa] ${longCjk}\n${"w".repeat(90)}`),
  ToolCallBlock: new m.ToolCallBlock(
    { tool_call_id: "t1", role: "helper-reviewer", name: "run_command", args: { CommandLine: "x".repeat(200), Cwd: longCjk } },
    () => true,
  ),
};
components.ToolCallBlock.update({ status: "failed", output_preview: `${longCjk}\n${"e".repeat(200)}` });
let checked = 0;
for (const width of [20, 24, 33, 40, 80, 120]) {
  for (const [name, component] of Object.entries(components)) {
    const lines = component.render(width);
    assert(Array.isArray(lines) && lines.length > 0, `${name} rendered nothing at ${width}`);
    lines.forEach((line, i) => {
      const w = visibleWidth(line);
      assert(w <= width, `${name} line ${i} is ${w} columns wide at width ${width}: ${JSON.stringify(line)}`);
      checked += 1;
    });
  }
}
// the frame stays a frame: corners on the first and last line, borders on every row in between
const frame = components.FramedOverlay.render(20);
assert.match(frame[0], /╭/);
assert.match(frame.at(-1), /╰.*╯/);
assert.equal(visibleWidth(frame.at(-1)), 20);
// the header's rule spans exactly the width
assert.equal(visibleWidth(components.HeaderBanner.render(20).at(-1)), 20);

// ── A06: tool blocks are keyed by session and call id ──
ui.reply("init", { snapshot: { session_id: "s1", busy: false }, models: [{ value: "m1" }], efforts: [{ value: "low" }] });
ui.reply("turn_start", {});
ui.reply("tool_call", { session_id: "s1", tool_call_id: "t1", name: "first" });
ui.reply("tool_call", { session_id: "s2", tool_call_id: "t1", name: "second" });  // same id after /clear
ui.reply("tool_call_update", { session_id: "s1", tool_call_id: "t1", status: "failed" });
const blocks = ui.transcript.children.filter((b) => b.toolCallId === "t1");
assert.equal(blocks.length, 2);
assert.equal(blocks[0].status, "failed");
assert.equal(blocks[1].status, "in_progress");
assert.notEqual(m.toolBlockKey({ session_id: "s1", tool_call_id: "t1" }), m.toolBlockKey({ session_id: "s2", tool_call_id: "t1" }));

// ── A06: the snapshot's idle state clears a busy turn whose turn_end never came ──
assert.equal(ui.activity.children.length, 1);
ui.screen.input("escape");
assert.deepEqual(ui.sent.at(-1), { type: "cancel" });
ui.reply("status", { snapshot: { session_id: "s2", busy: true } });
assert.equal(ui.activity.children.length, 1);
ui.reply("status", { snapshot: { session_id: "s2", busy: false } });
assert.equal(ui.activity.children.length, 0);
const beforeEsc = ui.sent.length;
ui.screen.input("escape");
assert.equal(ui.sent.length, beforeEsc);  // idle now: Esc no longer sends cancel
// a turn_end with an error also ends the busy state
ui.reply("turn_start", {});
assert.equal(ui.activity.children.length, 1);
ui.reply("turn_end", { result: null, error: "RuntimeError: boom" });
assert.equal(ui.activity.children.length, 0);

// ── A06: busy=true in a snapshot alone (as during /compact, with no turn_start) makes the frontend busy ──
ui.reply("status", { snapshot: { session_id: "s2", busy: true } });
assert.equal(ui.activity.children.length, 1);  // the loader shows
let beforeKey = ui.sent.length;
ui.screen.input("escape");
assert.deepEqual(ui.sent.slice(beforeKey), [{ type: "cancel" }]);
beforeKey = ui.sent.length;
ui.screen.input("ctrl+c");
assert.deepEqual(ui.sent.slice(beforeKey), [{ type: "cancel" }]);
ui.reply("status", { snapshot: { session_id: "s2", busy: true } });  // still busy: one loader, no change
assert.equal(ui.activity.children.length, 1);
ui.reply("status", { snapshot: { session_id: "s2", busy: false } });
assert.equal(ui.activity.children.length, 0);
beforeKey = ui.sent.length;
ui.screen.input("escape");
assert.equal(ui.sent.length, beforeKey);

// an init snapshot that is busy (attached mid-turn) is synced too, and its empty choices replace the defaults
const mid = await launch();
mid.reply("init", { snapshot: { session_id: "s9", busy: true }, models: [], efforts: [] });
assert.equal(mid.activity.children.length, 1);
mid.screen.input("escape");
assert.deepEqual(mid.sent.filter((f) => f.type === "cancel"), [{ type: "cancel" }]);
const midEfforts = mid.editor.autocomplete.commands.find((c) => c.name === "effort").getArgumentCompletions("");
assert.equal(midEfforts.length, 0);

// ── A06: empty model / effort lists replace stale choices ──
// Array.from: the frontend runs in its own vm realm, so copy its arrays into this one before comparing
const completions = (name) => Array.from(
  ui.editor.autocomplete.commands.find((c) => c.name === name).getArgumentCompletions(""), (item) => ({ ...item }),
);
assert.deepEqual(completions("model").map((i) => i.value), ["m1"]);
ui.reply("status", { snapshot: { busy: false }, models: [], efforts: [] });
assert.deepEqual(completions("model"), []);
assert.deepEqual(completions("effort"), []);

// ── A06: a handler error is shown as a notice, not swallowed as malformed JSON ──
const before = ui.transcript.children.length;
ui.raw("{not json\n");
assert.equal(ui.transcript.children.length, before);  // malformed frames are still ignored quietly
ui.reply("init", { replayed_messages: [null] });
const notice = ui.transcript.children.at(-1);
assert.match(String(notice.badge), /frontend/);
assert.match(notice.text, /init/);

// ── g4 Part 2: /login and /reconnect are offered, explained and sent to the host ──
const acct = await launch();
acct.reply("init", { snapshot: { session_id: "s1", busy: false }, models: [{ value: "m1" }, { value: "m2" }] });
const names = Array.from(acct.editor.autocomplete.commands, (c) => c.name);
assert(names.includes("login") && names.includes("reconnect"), names.join(","));
acct.editor.onSubmit("/help");
const helpText = acct.transcript.children.at(-1).text;
assert.match(helpText, /\/login/);
assert.match(helpText, /\/reconnect/);
acct.editor.onSubmit("/login");
assert.deepEqual(acct.sent.at(-1), { type: "slash", line: "/login" });
acct.editor.onSubmit("/reconnect");
assert.deepEqual(acct.sent.at(-1), { type: "slash", line: "/reconnect" });

assert(names.includes("handoff"));
assert.match(helpText, /\/handoff \[last\|<id>\]/);
for (const line of ["/handoff", "/handoff last", "/handoff deadbeef"]) {
  acct.editor.onSubmit(line);
  assert.deepEqual(acct.sent.at(-1), { type: "slash", line });
}
const handed = await launch();
handed.reply("tool_call", { session_id: "old", tool_call_id: "old-tool", name: "earlier" });
const destination = "ab12cd34-0000-4000-8000-000000000002";
handed.reply("session_handoff", {
  from_session_id: "deadbeef-0000-4000-8000-000000000001", to_session_id: destination,
  replayed_messages: [{ role: "user", text: "继续检查发布说明。" }, { role: "assistant", text: "草稿已准备好。" }],
});
handed.reply("init", { snapshot: { session_id: destination }, replayed_messages: [] });
const recap = handed.transcript.children;
assert.match(recap[0].badge, /上下文交接/);
assert.match(recap[0].text, /deadbeef → ab12cd34.*本地历史摘要/);
assert.equal(recap.filter((block) => block.badge).length, 1);
assert(!recap.some((block) => block.toolCallId));
assert(recap[1] instanceof handed.mod.UserMessageBlock);
assert.equal(recap[1].text, "继续检查发布说明。");
assert(recap.at(-1) instanceof Markdown);
assert.equal(recap.at(-1).text, "草稿已准备好。");
for (const width of [20, 40, 80]) {
  for (const line of recap[0].render(width)) {
    assert(visibleWidth(line) <= width, line);
    checked++;
  }
}

// ── /login hands the terminal over (suspend_tty) and takes it back (resume_tty); nothing draws meanwhile ──
acct.editor.onSubmit("/model");  // an open picker
assert(acct.screen.overlay);
acct.reply("status", { snapshot: { session_id: "s1", busy: true } });  // the loader shows
assert.equal(acct.activity.children.length, 1);
const startsBefore = acct.screen.starts;
acct.reply("suspend_tty", {});
assert.equal(acct.screen.stops, 1);
assert.equal(acct.screen.overlay, null);  // overlays closed
assert.equal(acct.activity.children.length, 0);  // loader hidden
assert.deepEqual(acct.sent.at(-1), { type: "tty_suspended" });
const rendersSuspended = acct.screen.renders;
acct.reply("system_log", { text: "an event during the login" });
acct.reply("status", { snapshot: { session_id: "s1", busy: true } });
assert.equal(acct.screen.renders, rendersSuspended);  // never drawn over the login
const sentBeforeSigint = acct.sent.length;
acct.signals.SIGINT();  // Ctrl+C in the login is the login's: the frontend does not quit
assert.equal(acct.sent.length, sentBeforeSigint);
acct.reply("resume_tty", {});
assert.equal(acct.screen.starts, startsBefore + 1);
assert(acct.screen.renders > rendersSuspended);
assert.equal(acct.activity.children.length, 1);  // still busy (the reconnect): the loader is back
assert.match(acct.transcript.children.at(-1).text, /an event during the login/);  // kept, drawn now
acct.reply("resume_tty", {});  // a second resume is harmless
assert.equal(acct.screen.starts, startsBefore + 1);
acct.reply("status", { snapshot: { session_id: "s1", busy: false } });

// ── quota / sign-in / billing failures say how to switch accounts, once per turn ──
const accountNotices = () => acct.transcript.children.filter((b) => String(b.badge || "").includes("[账号]"));
acct.reply("turn_start", { origin: "hansa_untrusted" });  // an inbox turn too
acct.reply("turn_end", { result: null, error: "RuntimeError: 429", error_kind: "rate_limit" });
assert.equal(accountNotices().length, 1);
for (const word of [/\/login/, /\/reconnect/, /收件箱/, /保留/, /rate_limit/]) assert.match(accountNotices()[0].text, word);
acct.reply("auth_notice", { error_kind: "rate_limit", text: "[账号] same turn again" });
assert.equal(accountNotices().length, 1);  // the host's notice for the same turn is not shown twice
acct.reply("turn_start", {});
acct.reply("turn_end", { result: null, error: "x", error_kind: "overloaded" });
assert.equal(accountNotices().length, 1);  // other failures get no account notice
acct.reply("auth_notice", { error_kind: "billing_error", text: "[账号] billing notice from the host" });
assert.equal(accountNotices().length, 2);
assert.equal(accountNotices()[1].text, "billing notice from the host");
assert.equal(m.authErrorNotice("server_error"), "");
for (const width of [20, 40, 80]) {
  for (const line of accountNotices()[0].render(width)) assert(visibleWidth(line) <= width, line);
}

// ── t0114: each of the three account error kinds, on its own turn_end, gets the notice naming that kind ──
for (const kind of ["rate_limit", "authentication_failed", "billing_error"]) {
  const before = accountNotices().length;
  acct.reply("turn_start", {});
  acct.reply("turn_end", { result: null, error: "RuntimeError: x", error_kind: kind });
  assert.equal(accountNotices().length, before + 1, kind);
  const text = accountNotices().at(-1).text;
  for (const word of [/\/login/, /\/reconnect/, /收件箱/, /保留/]) assert.match(text, word, kind);
  assert(text.includes(`（${kind}）`), `${kind}: ${text}`);
  assert.equal(m.authErrorNotice(kind), text);
  assert(m.AUTH_ERROR_WHAT[kind], kind);
}
assert.deepEqual(Object.keys(m.AUTH_ERROR_WHAT).sort(), ["authentication_failed", "billing_error", "rate_limit"]);

process.stdout.write(`ok ${checked} rendered lines within width (${real ? "real pi-tui" : "stand-in"} width helpers)\n`);
