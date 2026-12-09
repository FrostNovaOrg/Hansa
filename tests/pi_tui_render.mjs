// Render and state checks for the pi-tui frontend (hansa/acp_host/pi_tui/main.mjs).
// usage: node tests/pi_tui_render.mjs [MAIN_MJS [PI_TUI_DIST_INDEX_JS]]
// With the second argument the real @earendil-works/pi-tui components and width helpers are available.
// Without it, width helpers measure with stand-ins (ANSI escapes are zero-width, wide characters two columns).
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { EventEmitter } from "node:events";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import vm from "node:vm";

if (!vm.SourceTextModule) {
  const result = spawnSync(process.execPath, [...process.execArgv, "--experimental-vm-modules", ...process.argv.slice(1)],
    { stdio: "inherit" });
  if (result.error) throw result.error;
  process.exit(result.status ?? 1);
}

const source = readFileSync(process.argv[2] ?? new URL("../hansa/acp_host/pi_tui/main.mjs", import.meta.url), "utf8");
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

// Stand-in for pi-tui's CombinedAutocompleteProvider, matching its slash-command behaviour: typed text offers a
// command's argument completions; a forced request (Tab) goes to path completion, which finds nothing here.
class StubAutocompleteProvider {
  constructor(commands) { this.commands = commands; }
  async getSuggestions(lines, cursorLine, cursorCol, options = {}) {
    const before = String(lines[cursorLine] || "").slice(0, cursorCol).trimStart();
    if (options.force || !before.startsWith("/") || !before.includes(" ")) return null;
    const space = before.indexOf(" ");
    const command = this.commands.find((c) => c.name === before.slice(1, space));
    const items = command?.getArgumentCompletions ? await command.getArgumentCompletions(before.slice(space + 1)) : [];
    return items?.length ? { items, prefix: before.slice(space + 1) } : null;
  }
}

// launch({ realComponents: true }) uses pi-tui's own components, autocomplete provider and key matching
// (only when the pi-tui dist path is given); keys are then sent as the terminal's byte sequences.
async function launch({ realComponents = false, terminalRows } = {}) {
  const useReal = Boolean(realComponents && real);
  const sent = [];
  const socket = Object.assign(new EventEmitter(), {
    setEncoding() {},
    write(line) { sent.push(JSON.parse(line)); },
    end() { this.ended = true; },
  });
  let screen;
  const signals = {};
  const exitCodes = [];
  const imports = {
    "node:fs": { default: { readFileSync: () => "tok", unlinkSync() {} } },
    "node:net": { default: { createConnection: () => socket } },
    "node:process": {
      default: {
        argv: ["node", "main.mjs", "--socket", "s", "--token-file", "t"], cwd: () => "/desk",
        on(name, fn) { signals[name] = fn; },
        exit(code) { exitCodes.push(code); },
      },
    },
    "@earendil-works/pi-tui": {
      Container: useReal ? real.Container : Container,
      Markdown: useReal ? real.Markdown : Markdown,
      Text: useReal ? real.Text : Text,
      Spacer: useReal ? real.Spacer : class {},
      ProcessTerminal: class { get rows() { return screen?.terminalRows ?? terminalRows; } },
      CombinedAutocompleteProvider: useReal ? real.CombinedAutocompleteProvider : StubAutocompleteProvider,
      Editor: useReal ? real.Editor : class {
        text = "";
        cursor = 0;
        history = [];
        autocompleteOpen = false;
        getText() { return this.text; }
        getExpandedText() { return this.text; }
        setText(text) { this.text = text; this.cursor = text.length; }
        setCursor(index) { this.cursor = index; }
        insertTextAtCursor(text) {
          this.text = this.text.slice(0, this.cursor) + text + this.text.slice(this.cursor);
          this.cursor += text.length;
        }
        addToHistory(text) { this.history.push(text); }
        isShowingAutocomplete() { return this.autocompleteOpen; }
        setAutocompleteProvider(provider) { this.autocomplete = provider; }
      },
      Loader: real ? class extends real.Loader {
        start() { this.updateDisplay(); }  // render the real loader without a spinner timer in the fixture
      } : class {
        constructor(_tui, _spinner, _messageColor, message) { this.message = message; }
        setMessage(message) { this.message = message; }
        render(width) { return ["", ...wrapTextWithAnsi(`⠋ ${this.message}`, width - 2).map((line) => ` ${line} `)]; }
        stop() {}
      },
      SelectList: useReal ? real.SelectList : class {
        constructor(items, maxVisible) { this.items = items; this.maxVisible = maxVisible ?? items.length; }
        setSelectedIndex(index) { this.selectedIndex = index; }
        getSelectedItem() { return this.items[this.selectedIndex || 0]; }
        // like the real SelectList: maxVisible rows around the selected one (then "(i/n)"), never wider than the width
        render(width) {
          const sel = this.selectedIndex || 0;
          const mv = Math.max(1, this.maxVisible);
          const start = Math.max(0, Math.min(sel - Math.floor(mv / 2), this.items.length - mv));
          const end = Math.min(start + mv, this.items.length);
          const rows = this.items.slice(start, end).map((i, k) => truncateToWidth(
            `${start + k === sel ? "→ " : "  "}${i.label}  ${i.description || ""}`.trimEnd(), width, ""));
          if (start > 0 || end < this.items.length) rows.push(`  (${sel + 1}/${this.items.length})`);
          return rows;
        }
        invalidate() {}
        handleInput(data) {
          const index = this.selectedIndex || 0;
          if (data === "up") this.setSelectedIndex((index - 1 + this.items.length) % this.items.length);
          if (data === "down") this.setSelectedIndex((index + 1) % this.items.length);
          if (data === "enter") this.onSelect?.(this.getSelectedItem());
          if (data === "escape") this.onCancel?.();
        }
      },
      TuiMainScreen: class extends Container {
        constructor() { super(); screen = this; }
        setClearOnShrink() {}
        setFocus(component) { this.focus = component; }
        requestRender() { this.renders = (this.renders || 0) + 1; }
        addInputListener(fn) { this.input = fn; }
        start() { this.starts = (this.starts || 0) + 1; }
        stop() { this.stops = (this.stops || 0) + 1; }
        showOverlay(overlay, options) {
          this.overlay = overlay;
          this.overlayOptions = options;
          return { hide: () => { this.overlay = null; } };
        }
      },
      // a line feed reads as both "enter" and "ctrl+j", as in pi-tui
      matchesKey: useReal ? real.matchesKey : (data, key) => data === key || (data === "\n" && ["enter", "ctrl+j"].includes(key)),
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
  const [, transcript, activitySpacer, activity, queuePanel, inputHint] = screen.children;
  const editor = screen.focus;
  return {
    mod: entry.namespace, screen, sent, editor, transcript, activitySpacer, activity, queuePanel, inputHint,
    signals, socket, exitCodes,
    reply: (type, fields) => socket.emit("data", JSON.stringify({ type, ...fields }) + "\n"),
    raw: (chunk) => socket.emit("data", chunk),
    // what the TUI does with a key: the input listeners first, then the overlay or the focused editor
    press(data) {
      const result = screen.input(data);
      if (result?.consume) return result;
      (screen.overlay || editor).handleInput(result?.data ?? data);
      return result;
    },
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
    challenges: [{ tool_call_id: "one" }, { tool_call_id: "two" }],
  },
  serveSummary: { running: 3, review: 2, releases: 1, asks: 4, at: 0 },
  connected: true, busy: true, toolDetailMode: "all", queuedPrompts: 5, ctrlCHint: true,
};
const list = { render: (w) => [`${"x".repeat(w + 30)}`, longCjk, ""], invalidate() {}, handleInput() {} };
const components = {
  HeaderBanner: new m.HeaderBanner(state),
  RuleLine: new m.RuleLine(),
  FooterBar: new m.FooterBar(state),
  InputHintLine: new m.InputHintLine(state),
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
// g6: a long unified diff in the expanded (Ctrl+O) view, and the pending-queue panel
const diffLines = [
  "diff --git a/hansa/acp_host/pi_tui/main.mjs b/hansa/acp_host/pi_tui/main.mjs",
  "--- a/hansa/acp_host/pi_tui/main.mjs",
  "+++ b/hansa/acp_host/pi_tui/main.mjs",
  "@@ -1,60 +1,60 @@ function main() {",
];
for (let i = 0; i < 30; i++) diffLines.push(`-old line ${i} ${longCjk}`, `+new line ${i} ${"n".repeat(90)}`);
const diffText = diffLines.join("\n");
components.ToolCallBlockDiff = new m.ToolCallBlock(
  { tool_call_id: "d1", role: "coordinator", name: "run_command", args: { CommandLine: "git diff" } }, () => true,
);
components.ToolCallBlockDiff.update({ status: "completed", output_preview: diffText });
const queueState = {
  queuedItems: [
    { id: 1, preview: longCjk }, { id: 2, preview: "z".repeat(150) }, { id: 3, preview: "short" },
    { id: 4, preview: "four" }, { id: 5, preview: "five" }, { id: 6, preview: "six" }, { id: 7, preview: "seven" },
  ],
};
components.PendingQueueBlock = new m.PendingQueueBlock(queueState);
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

// ── g9: a desk renamed on the web page reaches the header through the next status frame ──
{
  const named = await launch();
  const header = named.screen.children[0];
  named.reply("init", { desk_name: "old-desk", snapshot: { session_id: "s1", busy: false } });
  assert.match(header.render(80).join("\n"), /old-desk/);
  const rendersBefore = named.screen.renders || 0;
  named.reply("status", { desk_name: "renamed-desk", snapshot: { session_id: "s1", busy: false, desk_name: "renamed-desk" } });
  assert.equal(named.screen.renders > rendersBefore, true);  // the status frame re-renders
  const shown = header.render(80).join("\n");
  assert.match(shown, /renamed-desk/);
  assert.doesNotMatch(shown, /old-desk/);
  // an older host's status without a name leaves the shown name alone; the snapshot's name serves when alone
  named.reply("status", { snapshot: { session_id: "s1", busy: false } });
  assert.match(header.render(80).join("\n"), /renamed-desk/);
  named.reply("status", { desk_name: "  ", snapshot: { session_id: "s1", busy: false, desk_name: "from-snapshot" } });
  assert.match(header.render(80).join("\n"), /from-snapshot/);
}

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

const ESC = "\x1b";
const plain = (s) => String(s).replace(/\x1b\[[0-9;]*m/g, "");
const widthsOk = (name, lines, width) => {
  for (const line of lines) {
    assert(visibleWidth(line) <= width, `${name} at ${width}: ${JSON.stringify(line)}`);
    checked += 1;
  }
};

async function checkStatusFooter() {
  const app = await launch({ realComponents: Boolean(real) });
  const footer = app.screen.children.at(-1);
  const at = Date.now() / 1000;
  const page = "https://example.invalid/desk";
  const snapshot = {
    model: "gemini", thought_level: "high", context_used: 400_000,
    auto_approve: { mode: "lockdown", tier0_allow: 2, tier1_cache_hit: 1, tier2_allow: 2, lockdown_denials: 2 },
    busy_submit_mode: "queue",
    challenges: [{}, {}], approval_lockdown: ["session"],
    keepalive: { state: "active", next_ping_in_sec: 200, cache_hits: 3, workers_extending: true },
    active_helpers: [{ role: "scout", background: true }], pending_steers: 2,
    inbox_retry_paused: "rate_limit\n\u0007", inbox_pending: "4", stall: { stalled: true, elapsed_sec: 12.6 },
  };
  const render = (width = 120) => {
    const lines = footer.render(width);
    assert.equal(lines.length, 3, `footer height at ${width}`);
    widthsOk("status footer", lines, width);
    assert(lines.every((line) => !line.includes(page)));
    return lines;
  };
  app.reply("init", { desk_name: "fallback", snapshot });
  assert.match(render()[0], /fallback.*\x1b\[31m后台未运行/);
  const update = (summary) => app.reply("status", { serve_summary: { at, page, ...summary } });
  update({ at: at - 190, desk: "old", paused: true, todos: 2, usd_24h: 10 });
  assert.match(render()[0], /old.*\x1b\[31m后台停更 3m/);
  assert.doesNotMatch(render()[0], /派发暂停|待办:|24h \$/);

  update({ desk: "Desk\u0085\nA\u0007", paused: true, disk_low: true, memory_low: true,
    api_errors_since: new Date(2025, 4, 1, 9, 7).getTime() / 1000,
    push_failed: ["bark", "https://push.invalid/key", "svc_2", "x\n", {}], releases: 2, todos: 3,
  });
  const alertLine = render()[0];
  assert.match(alertLine, /\x1b\[1mDesk A\x1b\[0m/);
  const red = (label) => `${ESC}[1;31m${label}${ESC}[0m`;
  const alerts = ["派发暂停", "磁盘低", "内存低", "API出错(09:07)", "推送失败:bark,svc_2"].map(red);
  const alertAndWait = [...alerts, `${ESC}[1;35m发布:2${ESC}[0m`, red("待办:3")];
  let from = 0;
  for (const badge of alertAndWait) {
    const index = alertLine.indexOf(badge, from);
    assert(index >= 0, `missing or out of order: ${plain(badge)}`);
    from = index + badge.length;
  }
  assert.doesNotMatch(plain(alertLine), /\p{Cc}|push\.invalid/);
  const narrowAlert = render(30)[0];
  assert(narrowAlert.includes(red("派发暂停")));
  assert(narrowAlert.includes(red("磁盘低")));
  assert.doesNotMatch(narrowAlert, /待办|24h \$/);

  const work = [null, { kind: "unknown", id: 1 }, { kind: "release", id: "9" }, { kind: "release", id: 9 },
    { kind: "watch", id: 11 }, { kind: "try", lane: "codex" }, { kind: "try", lane: 42 }];
  update({ desk: "demo", releases: 2, todos: 3, asks: 99, running: 1, queued: 2, review: 3, failed_24h: 4,
    no_channel: true, at_work: work, usd_24h: 132.8 });
  const [desk, session, interaction] = render();
  assert.match(plain(desk), /发布:2 待办:3 进行:1 待跑:2 待审:3 24h失败:4 发布#9进行中 发布#11监测 \+1项 无提醒渠道 +24h \$133/);
  assert.doesNotMatch(desk, /ask|99|空闲|排队|codex/);
  assert.match(plain(session), /gemini \(high\) \[锁死\] 拒:2 待批:2 输入:排队 审批:lockdown cache:3m20s\(3✓\)\+w helpers:scout\(bg\)/);
  assert.match(render(140)[1], /ctx .*\[HIGH\]/);
  assert(session.includes(red("[锁死]")));
  assert.match(session, /\x1b\[33m审批:lockdown\x1b\[0m/);
  assert.match(session, /\x1b\[31m拒:2\x1b\[0m/);
  assert.match(session, /\x1b\[1;33m待批:2\x1b\[0m/);
  assert.match(session, /\x1b\[33m输入:排队\x1b\[0m/);
  assert.match(interaction, /\x1b\[1;33m收件箱暂停\(rate_limit\)\x1b\[0m/);
  assert.match(interaction, /\x1b\[36m收件箱:4\x1b\[0m/);
  assert.match(interaction, /\[STALL 13s\]/);
  assert.doesNotMatch(interaction, /Ctrl\+O|\/help|\/quit/);

  app.reply("status", { queued_prompts: 5 });
  app.press(real ? "\x0f" : "ctrl+o");
  assert.match(plain(render()[2]), /工具详情:最近\/失败 排队:5 引导:2/);
  assert.match(render(20)[2], /工具详情:最近\/失败/);
  assert.match(render(30)[2], /引导:2/);
  assert.doesNotMatch(render(30)[2], /排队:|Ctrl\+O|\/help|\/quit/);
  for (let width = 20; width <= 120; width++) {
    const [, sessionLine] = render(width);
    assert.match(sessionLine, /\[锁死\]/);
    assert.doesNotMatch(sessionLine, /auto auto|\bA:|\bD:/);
  }
  app.reply("status", { snapshot: { ...snapshot, model: "gemini-4-neon" } });
  assert.match(plain(render(60)[1]), /\[锁死\] 拒:2 待批:2 输入:排队/);
  app.press(real ? "\x03" : "ctrl+c");
  assert.match(app.inputHint.render(120)[0], /\x1b\[33m再按一次 Ctrl\+C 退出\x1b\[0m/);

  update({ at_work: [{ kind: "try", lane: "a\u001b\nb" + "z".repeat(30), target: page }], usd_24h: 0 });
  assert.match(plain(render()[0]), /工作线a bz{17}试跑 +24h \$0/);
  assert.doesNotMatch(render()[0], /空闲/);
  update({ desk: "x", no_channel: true, usd_24h: 0 });
  assert.match(plain(render()[0]), /空闲 无提醒渠道 +24h \$0/);
  assert.match(render(23)[0], /空闲.*24h \$0/);
  assert.doesNotMatch(render(23)[0], /无提醒渠道/);
  assert.match(render(20)[0], /空闲/);
  update({ desk: 12, asks: 9, paused: "true", disk_low: 1, memory_low: [], api_errors_since: Number.MAX_VALUE,
    push_failed: ["z".repeat(21), "one", "two", "three", "four", "five", "six"], no_channel: 1,
    releases: -1, todos: "2", running: 1.5, queued: -5, review: null, failed_24h: true, usd_24h: -1,
    at_work: [{ kind: "watch", id: 0 }, { kind: "try", lane: "\u0000\n" }],
  });
  const clean = plain(render()[0]);
  assert.match(clean, /fallback.*推送失败:one,two,three,four,five 空闲/);
  assert.doesNotMatch(clean, /six|派发暂停|磁盘低|内存低|API出错|无提醒渠道|发布:|待办:|进行:|待跑:|待审:|24h|监测|试跑/);
  update({ at: "123", usd_24h: 0 });
  assert.match(render()[0], /后台未运行/);
  assert.doesNotMatch(render()[0], /24h \$/);
  app.reply("status", { snapshot: { model: "gemini", context_used: 440_000, approval_lockdown: "session" } });
  assert.match(render()[1], /\[ROTATE\]/);
  assert.doesNotMatch(render()[1], /锁死|待批:/);
  assert.doesNotMatch(render()[2], /收件箱|引导:|STALL/);
  app.press(real ? "\x0f" : "ctrl+o");
  app.press(real ? "\x0f" : "ctrl+o");
  for (const mode of ["auto", "autonomous"]) {
    app.reply("status", { queued_prompts: 0, snapshot: { model: "gemini-4-neon", busy: false,
      auto_approve: { mode, tier0_allow: 2 } } });
    for (let width = 20; width <= 120; width++) {
      const lines = footer.render(width);
      assert.equal(lines.length, 2);
      widthsOk("idle status footer", lines, width);
      assert.doesNotMatch(lines[1], /auto|\bA:|\bD:|审批:|拒:|待批:|输入:|锁死/);
      if (width >= 60) assert.match(plain(lines[1]), / {2,}ctx .*\) $/);
    }
  }
}
await checkStatusFooter();

{
  const actions = "Ctrl+O 工具 · /help · /quit";
  const paste = "Ctrl+V 贴图";
  const lines = [
    [new m.InputHintLine({ connected: true }), [actions, "/help · /quit"], /\x1b\[90m/],
    [new m.InputHintLine({ connected: true, snapshot: { clipboard_has_image: true } }),
      [`${paste} · ${actions}`, `${paste} · /help`, paste], /\x1b\[36mCtrl\+V 贴图/],
    [new m.InputHintLine({ connected: true, ctrlCHint: true, snapshot: { clipboard_has_image: true } }),
      ["再按一次 Ctrl+C 退出"], /\x1b\[33m/],
    [new m.InputHintLine({ disconnected: true, ctrlCHint: true, snapshot: { clipboard_has_image: true } }),
      ["Enter/q/Ctrl+C 退出"], /\x1b\[2m/],
  ];
  for (const [hint, choices, color] of lines) {
    for (let width = 20; width <= 120; width++) {
      const rendered = hint.render(width);
      assert.equal(rendered.length, 1);
      const choice = choices.find((text) => visibleWidth(text) <= width);
      assert.equal(plain(rendered[0]), " ".repeat(width - visibleWidth(choice)) + choice);
      assert.match(rendered[0], color);
      widthsOk("right-aligned input hint", rendered, width);
    }
  }
  assert.equal(plain(lines[0][0].render(6)[0]), "");
  assert.equal(plain(lines[1][0].render(6)[0]), "");
  assert.equal(plain(lines[1][0].render(12)[0]).trimStart(), paste);
  assert.doesNotMatch(components.HeaderBanner.render(120).join("\n"), /Alt\+|Ctrl\+V/);
}

// ── g6 (3): the expanded tool view shows up to 40 output lines and colours unified diffs ──
{
  assert.equal(m.TOOL_OUTPUT_LINES_EXPANDED, 40);
  const lines = components.ToolCallBlockDiff.render(200);
  const outRows = lines.filter((l) => plain(l).includes("┆"));
  // 40 output lines (none wraps at 200 columns) plus the "more lines" row
  assert.equal(outRows.length, 41);
  assert.match(plain(outRows.at(-1)), /另有 24 行未显示/);
  const row = (prefix) => outRows.find((l) => plain(l).replace(/^\s*┆ /, "").startsWith(prefix));
  assert(row("diff --git").includes(`${ESC}[1mdiff --git`), "diff --git is bold");
  assert(row("@@ ").includes(`${ESC}[36m@@`), "@@ hunk header is cyan");
  assert(row("+new line 0").includes(`${ESC}[32m+new`), "+ line is green");
  assert(row("-old line 0").includes(`${ESC}[31m-old`), "- line is red");
  assert(!row("+++ b/").includes(`${ESC}[32m`), "+++ file header is not green");
  assert(!row("--- a/").includes(`${ESC}[31m`), "--- file header is not red");
  for (const width of [20, 40, 80]) widthsOk("diff view", components.ToolCallBlockDiff.render(width), width);
  // every wrapped piece of a long + line stays green on its own row
  const wrapped = components.ToolCallBlockDiff.render(40).filter((l) => plain(l).includes("nnnn"));
  assert(wrapped.length > 1 && wrapped.every((l) => l.includes(`${ESC}[32m`)));
  // collapsed (Ctrl+O off): one summary line, no output
  const collapsed = new m.ToolCallBlock({ tool_call_id: "d2", name: "run_command", args: {} }, () => false);
  collapsed.update({ status: "completed", output_preview: diffText });
  assert.equal(collapsed.render(80).length, 1);
  // plain output with "- item" bullets is not mistaken for a diff
  assert.equal(m.looksLikeDiff("- item one\n- item two\n+ note"), false);
  assert.equal(m.looksLikeDiff("@@ -1 +1 @@\n-a\n+b"), true);
  assert.equal(m.looksLikeDiff("--- a/x\n+++ b/x\n-a\n+b"), true);
  const bullets = new m.ToolCallBlock({ tool_call_id: "d3", name: "read_file", args: {} }, () => true);
  bullets.update({ status: "completed", output_preview: "- item one\n- item two" });
  assert(!bullets.render(80).some((l) => l.includes(`${ESC}[31m- item`)));
  // a failed call that printed a patch (git diff --no-index exits 1) keeps the diff colours on its diff lines;
  // its other lines stay red
  const failed = new m.ToolCallBlock({ tool_call_id: "d4", name: "run_command", args: {} }, () => true);
  failed.update({ status: "failed", output_preview: [
    "diff --git a/old.txt b/new.txt", "index 1111111..2222222 100644", "--- a/old.txt", "+++ b/new.txt",
    "@@ -1,2 +1,2 @@", " same line", "-old value", "+new value", "warning: exit status 1"].join("\n") });
  const failedRows = failed.render(80).filter((l) => plain(l).includes("┆"));
  const failedRow = (prefix) => failedRows.find((l) => plain(l).replace(/^\s*┆ /, "").startsWith(prefix));
  assert(failedRow("diff --git").includes(`${ESC}[1mdiff --git`), "failed: diff --git is bold");
  assert(failedRow("@@ ").includes(`${ESC}[36m@@`), "failed: @@ is cyan");
  assert(failedRow("+new").includes(`${ESC}[32m+new`), "failed: + line is green");
  assert(failedRow("-old").includes(`${ESC}[31m-old`), "failed: - line is red");
  assert(failedRow("+++ b/").includes(`${ESC}[1m+++`) && !failedRow("+++ b/").includes(`${ESC}[32m`), "failed: +++ header");
  assert(failedRow("--- a/").includes(`${ESC}[1m---`) && !failedRow("--- a/").includes(`${ESC}[31m`), "failed: --- header");
  for (const other of ["index 1111111", " same line", "warning: exit"]) {
    assert(failedRow(other).includes(`${ESC}[31m`), `failed: non-diff line "${other}" stays red`);
  }
  for (const width of [20, 40, 80]) widthsOk("failed diff", failed.render(width), width);
  // failed output that is not a diff is still red throughout
  const failedPlain = new m.ToolCallBlock({ tool_call_id: "d6", name: "run_command", args: {} }, () => true);
  failedPlain.update({ status: "failed", output_preview: "-bash: nope: command not found\n+ trace line" });
  assert(failedPlain.render(80).filter((l) => plain(l).includes("┆")).every((l) => l.includes(`${ESC}[31m`)));
  assert.equal(m.diffLineColor("index abc"), null);
  // control sequences in tool output are dropped whole, tabs become spaces
  assert.equal(m.sanitizeTerminalText(`a${ESC}[2Jb\tc\u0007\r\nd`), "ab    c\nd");
  const noisy = new m.ToolCallBlock({ tool_call_id: "d5", name: "run_command", args: {} }, () => true);
  noisy.update({ status: "completed", output_preview: `ok${ESC}]0;title\u0007 done` });
  assert(!noisy.render(80).some((l) => l.includes(`${ESC}]`) || l.includes("\u0007")));
}

// ── g6 (1): pending-queue panel ──
{
  const panel = components.PendingQueueBlock;
  assert.deepEqual(Array.from(new m.PendingQueueBlock({ queuedItems: [] }).render(80)), []);
  const lines = panel.render(120).map(plain);
  assert.match(lines[0], /排队.*7 条/);
  assert.match(lines[1], /^\s+1\. 协调席/);
  assert.match(lines[3], /^\s+3\. short$/);
  assert.equal(lines.filter((l) => /^\s+\d+\. /.test(l)).length, 5);  // at most five rows, then a count
  assert.match(lines.at(-2), /还有 2 条/);
  assert(lines.at(-1).includes(m.QUEUE_PANEL_HINT));
  assert.doesNotMatch(m.QUEUE_PANEL_HINT, /Alt\+/);
  for (const word of ["/queue 选择", "空输入框 ↑ 撤回编辑", "/queue clear 清空"]) {
    assert(m.QUEUE_PANEL_HINT.includes(word), word);
  }
  // single-line previews: newlines and control characters never reach the panel
  const one = new m.PendingQueueBlock({ queuedItems: [{ id: 1, preview: `line one\nline two${ESC}[31m` }] });
  const oneLines = one.render(80);
  assert.equal(oneLines.length, 3);
  assert.match(plain(oneLines[1]), /1\. line one line two$/);
}

// ── g6 (1): messages enter the transcript on their own principal turn_start, in execution order ──
{
  const q = await launch();
  q.reply("init", { snapshot: { session_id: "s1", busy: false } });
  assert.equal(q.screen.children.at(-3), q.inputHint);
  assert.equal(q.screen.children.at(-2), q.editor);
  assert.equal(q.activitySpacer.render().length, 0);
  assert.doesNotMatch(q.inputHint.render(60)[0], /Ctrl\+V/);
  q.reply("status", { snapshot: { busy: false, clipboard_has_image: true } });
  assert.match(q.inputHint.render(60)[0], /Ctrl\+V 贴图/);
  q.reply("status", { snapshot: { busy: false, clipboard_has_image: false } });
  assert.doesNotMatch(q.inputHint.render(60)[0], /Ctrl\+V/);
  const users = () => q.transcript.children.filter((b) => b instanceof q.mod.UserMessageBlock).map((b) => b.text);
  q.editor.onSubmit("first question");
  assert.deepEqual(q.sent.at(-1), { type: "prompt", text: "first question" });
  assert.deepEqual(users(), []);  // not yet: it has not started
  q.reply("turn_start", { origin: "principal", text: "first question" });
  assert.deepEqual(users(), ["first question"]);
  assert.equal(q.activitySpacer.render().length, 1);
  q.editor.onSubmit("second question");
  q.reply("queue_update", { count: 1, items: [{ id: 2, preview: "second question" }] });
  assert.deepEqual(users(), ["first question"]);
  assert.match(plain(q.queuePanel.render(80)[1]), /1\. second question/);
  // inbox, system and keepalive turns never show as the principal's words
  for (const origin of ["hansa_untrusted", "system", "hansa_keepalive", "keepalive", undefined]) {
    q.reply("turn_start", { origin, text: `secret ${origin} prompt` });
  }
  assert.deepEqual(users(), ["first question"]);
  q.reply("turn_end", {});
  q.reply("queue_update", { count: 0, items: [] });
  assert.deepEqual(Array.from(q.queuePanel.render(80)), []);
  assert.equal(q.activitySpacer.render().length, 0);
  q.reply("queue_update", { count: 1, items: [{ id: 2, preview: "second question" }] });
  assert.equal(q.activitySpacer.render().length, 1);
  q.reply("turn_start", { origin: "principal", text: "second question" });
  assert.deepEqual(users(), ["first question", "second question"]);
  // an older host's count-only frames: a zero count clears a panel that was showing items
  q.reply("queue_update", { count: 1, items: [{ id: 9, preview: "nine" }] });
  assert.equal(q.queuePanel.render(80).length, 3);
  q.reply("status", { snapshot: { busy: true }, queued_prompts: 0 });
  assert.deepEqual(Array.from(q.queuePanel.render(80)), []);
  q.reply("queue_update", { count: 1, items: [{ id: 9, preview: "nine" }] });
  q.reply("queue_update", { count: 0 });
  assert.deepEqual(Array.from(q.queuePanel.render(80)), []);
  // a count-only status that is not zero leaves the known items alone
  q.reply("queue_update", { count: 1, items: [{ id: 9, preview: "nine" }] });
  q.reply("status", { snapshot: { busy: true }, queued_prompts: 1 });
  assert.equal(q.queuePanel.render(80).length, 3);
  // the 5-second status frame carries the queue too
  q.reply("status", { snapshot: { busy: true }, queued_prompts: 2,
    queued_items: [{ id: 3, preview: "third" }, { id: 4, preview: "fourth" }] });
  assert.match(plain(q.queuePanel.render(80)[0]), /2 条/);
  for (const width of [20, 40, 80]) widthsOk("queue panel", q.queuePanel.render(width), width);

  // Up in an empty editor (or Alt+Up) takes the newest queued prompt back for editing
  let before = q.sent.length;
  assert.equal(q.screen.input("up")?.consume, true);
  assert.deepEqual(q.sent.slice(before), [{ type: "pop_queued" }]);
  q.reply("queue_update", { count: 1, items: [{ id: 3, preview: "third" }] });
  q.reply("queue_popped", { id: 4, text: "fourth" });
  assert.equal(q.editor.text, "fourth");
  // with text in the editor plain Up is the editor's (history / cursor); Alt+Up still pops, inserting at the cursor
  before = q.sent.length;
  assert.equal(q.screen.input("up"), undefined);
  assert.equal(q.sent.length, before);
  assert.equal(q.screen.input("alt+up")?.consume, true);
  assert.deepEqual(q.sent.at(-1), { type: "pop_queued" });
  q.reply("queue_update", { count: 0, items: [] });
  q.reply("queue_popped", { id: 3, text: " third" });
  assert.equal(q.editor.text, "fourth third");
  // an empty pop (the queue drained meanwhile) leaves the editor alone
  q.reply("queue_popped", { id: 0, text: "" });
  assert.equal(q.editor.text, "fourth third");
  // nothing queued: Up and Alt+Up belong to the editor again
  q.editor.setText("");
  before = q.sent.length;
  assert.equal(q.screen.input("up"), undefined);
  assert.equal(q.screen.input("alt+up"), undefined);
  assert.equal(q.sent.length, before);
  // an open autocomplete list keeps Up even with prompts queued
  q.reply("queue_update", { count: 1, items: [{ id: 5, preview: "five" }] });
  q.editor.autocompleteOpen = true;
  assert.equal(q.screen.input("up"), undefined);
  q.editor.autocompleteOpen = false;

  // Enter while busy: clear the editor, keep it in history, send steer by default.
  q.editor.setText("  stop and look at the failing test  ");
  before = q.sent.length;
  assert.equal(q.screen.input("enter")?.consume, true);
  // sent as written: the leading and trailing spaces are the principal's (only the history entry is trimmed)
  assert.deepEqual(q.sent.slice(before), [{ type: "steer", text: "  stop and look at the failing test  " }]);
  assert.equal(q.editor.text, "");
  assert.equal(q.editor.history.at(-1), "stop and look at the failing test");
  // a slash command is not steered
  q.editor.setText("/compact");
  before = q.sent.length;
  assert.equal(q.screen.input("enter"), undefined);
  assert.equal(q.screen.input("alt+enter")?.consume, true);
  assert.equal(q.sent.length, before);
  assert.equal(q.editor.text, "/compact");
  assert.match(q.transcript.children.at(-1).text, /Enter/);
  q.editor.setText("/Queue clear");  // command names match whatever the case
  before = q.sent.length;
  q.screen.input("alt+enter");
  assert.equal(q.sent.length, before);
  // a draft that starts with a path is not a command: it is steered as written
  for (const draft of ["/tmp/example is where the log went", "/Users/someone/notes.md has the plan", "/compacting"]) {
    q.editor.setText(draft);
    before = q.sent.length;
    assert.equal(q.screen.input("alt+enter")?.consume, true);
    assert.deepEqual(q.sent.slice(before), [{ type: "steer", text: draft }], draft);
    assert.equal(q.editor.text, "");
  }
  // empty editor, or idle: Alt+Enter is left to the editor
  q.editor.setText("");
  assert.equal(q.screen.input("alt+enter"), undefined);
  q.reply("status", { snapshot: { busy: false } });
  q.editor.setText("idle text");
  before = q.sent.length;
  assert.equal(q.screen.input("alt+enter"), undefined);
  assert.equal(q.sent.length, before);
  assert.equal(q.editor.text, "idle text");
  q.editor.setText("");
  // /steer <text> steers; bare /steer explains itself; queue subcommands go to the host
  q.editor.onSubmit("/steer use the smaller fix");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "use the smaller fix" });
  // a multi-line /steer keeps its newlines and indentation; only "/steer" and its one separator are removed
  q.editor.onSubmit("/steer repair this\n  preserve indentation\n\n\tand this tab");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "repair this\n  preserve indentation\n\n    and this tab".replace("    ", "\t") });
  q.editor.onSubmit("/steer\n  first line indented\nsecond");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "  first line indented\nsecond" });
  q.editor.onSubmit("/STEER  two spaces");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: " two spaces" });
  assert.equal(m.steerArgument("/steer a\n  b"), "a\n  b");
  // Busy Enter also keeps a multi-line draft intact.
  q.reply("status", { snapshot: { busy: true } });
  q.editor.setText("line one\n  indented two");
  q.screen.input("enter");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "line one\n  indented two" });
  q.editor.setText("    first line indented\n  second\ntrailing  \n\n");
  q.screen.input("enter");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "    first line indented\n  second\ntrailing  \n\n" });
  q.reply("status", { snapshot: { busy: false } });
  // Enter on a /steer draft is taken before the editor trims its submission: every space and newline is kept
  q.editor.setText("/steer\n    first line indented\n\tinner tab\ntrailing  \n\n");
  before = q.sent.length;
  assert.equal(q.screen.input("enter")?.consume, true);
  assert.deepEqual(q.sent.slice(before), [{ type: "steer", text: "    first line indented\n\tinner tab\ntrailing  \n\n" }]);
  assert.equal(q.editor.text, "");
  assert.equal(q.editor.history.at(-1), "/steer\n    first line indented\n\tinner tab\ntrailing");
  q.editor.setText("  /steer   three spaces, one is the separator ");
  q.screen.input("enter");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "  three spaces, one is the separator " });
  q.reply("status", { snapshot: { busy: true, busy_submit_mode: "steer" } });
  const queuedDraft = "  /queue add\n  keep indentation\ntrailing  \n";
  q.editor.setText(queuedDraft);
  assert.equal(q.screen.input("enter")?.consume, true);
  assert.deepEqual(q.sent.at(-1), { type: "prompt", text: queuedDraft });
  for (const line of ["/steer mode", "/STEER mode queue", "/mode inject"]) {
    q.editor.onSubmit(line);
    assert.deepEqual(q.sent.at(-1), { type: "slash", line });
  }
  q.editor.setText("/steer mode queue");
  assert.equal(q.screen.input("enter")?.consume, true);
  assert.deepEqual(q.sent.at(-1), { type: "slash", line: "/steer mode queue" });

  const footer = q.screen.children.at(-1);
  q.editor.autocompleteOpen = true;
  assert.equal(q.screen.input("shift+tab"), undefined);
  q.editor.autocompleteOpen = false;
  assert.equal(q.screen.input("shift+tab")?.consume, true);
  assert.deepEqual(q.sent.at(-1), { type: "set_busy_submit_mode", mode: "queue" });
  assert.match(footer.render(80)[1], /输入:排队/);
  q.editor.setText("a queued prompt");
  before = q.sent.length;
  assert.equal(q.screen.input("enter"), undefined);
  assert.equal(q.sent.length, before);
  q.editor.onSubmit(q.editor.getText());
  assert.deepEqual(q.sent.at(-1), { type: "prompt", text: "a queued prompt" });
  assert.equal(q.screen.input("alt+enter")?.consume, true);
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "a queued prompt" });
  assert.equal(q.screen.input("shift+tab")?.consume, true);
  assert.deepEqual(q.sent.at(-1), { type: "set_busy_submit_mode", mode: "steer" });
  q.reply("status", { snapshot: { busy: true, busy_submit_mode: "queue" } });
  assert.match(footer.render(80)[1], /输入:排队/);
  q.reply("status", { snapshot: { busy: false } });
  // other drafts, an open completion menu, or "/steering" leave Enter to the editor
  for (const [draft, menu] of [["plain prompt  ", false], ["/steer", true], ["/steering wheel", false]]) {
    q.editor.setText(draft);
    q.editor.autocompleteOpen = menu;
    before = q.sent.length;
    assert.equal(q.screen.input("enter"), undefined, draft);
    assert.equal(q.sent.length, before, draft);
  }
  q.editor.autocompleteOpen = false;
  // Ctrl+J (a line feed) is the editor's newline, never a submit
  q.editor.setText("/steer first line");
  before = q.sent.length;
  assert.equal(q.screen.input("\n"), undefined);
  assert.equal(q.sent.length, before);
  // what reaches onSubmit (the editor's Enter) is steered as written too, trailing whitespace included
  q.editor.onSubmit("/steer keep this  \n\n");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "keep this  \n\n" });
  q.editor.onSubmit("/steer --cancel  interrupt here  \n");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: " interrupt here  \n", cancel: true });
  q.editor.onSubmit("/steer --cancellation is a word");
  assert.deepEqual(q.sent.at(-1), { type: "steer", text: "--cancellation is a word" });
  q.editor.setText("");
  before = q.sent.length;
  q.editor.onSubmit("/steer --cancel");
  q.editor.onSubmit("/steer");
  assert.equal(q.sent.length, before);
  assert.match(q.transcript.children.at(-1).text, /\/steer <text>/);
  for (const line of ["/queue clear", "/queue drop 1", "/queue edit 1", "/queue top 1", "/queue steer 1", "/paste-image"]) {
    q.editor.onSubmit(line);
    assert.deepEqual(q.sent.at(-1), { type: "slash", line });
  }
  // with an overlay open, Up / Alt+Up / Alt+Enter / Alt+V are the overlay's
  q.reply("status", { snapshot: { busy: true }, queued_items: [{ id: 6, preview: "six" }] });
  q.editor.onSubmit("/effort");
  assert(q.screen.overlay);
  q.editor.setText("text");
  before = q.sent.length;
  for (const key of ["up", "alt+up", "alt+enter", "ctrl+v", "shift+tab", "ctrl+g"]) {
    assert.equal(q.screen.input(key), undefined, key);
  }
  assert.equal(q.sent.length, before);
  q.screen.input("ctrl+c");  // closes the overlay
  assert.equal(q.screen.overlay, null);

  // Ctrl+V requests the clipboard image and insert_text puts its path at the cursor.
  q.editor.setText("see ");
  before = q.sent.length;
  assert.equal(q.screen.input("ctrl+v")?.consume, true);
  assert.deepEqual(q.sent.slice(before), [{ type: "paste_image" }]);
  const renders = q.screen.renders;
  q.reply("insert_text", { text: "/desk/.hansa/attachments/pasted-1.png" });
  assert.equal(q.editor.text, "see /desk/.hansa/attachments/pasted-1.png");
  assert(q.screen.renders > renders);
  q.reply("insert_text", { text: "" });
  assert.equal(q.editor.text, "see /desk/.hansa/attachments/pasted-1.png");
  // mid-draft: the path goes where the cursor is, not at the end
  q.editor.setText("compare  with the old one");
  q.editor.setCursor("compare ".length);
  q.reply("insert_text", { text: "/desk/a.png" });
  assert.equal(q.editor.text, "compare /desk/a.png with the old one");

  // Tab after a pasted "/approve " or "/queue cl" (a forced completion) offers the command's arguments
  q.reply("status", { snapshot: { busy: false, challenges: [{ tool_call_id: "call-1", tool_name: "run_command", risk: "high" }] } });
  const forced = async (line) => {
    const r = await q.editor.autocomplete.getSuggestions([line], 0, line.length, { force: true });
    return r ? { prefix: r.prefix, values: Array.from(r.items, (i) => i.value) } : null;
  };
  assert.deepEqual(await forced("/approve "), { prefix: "", values: ["last", "call-1"] });
  assert.deepEqual(await forced("/approve ca"), { prefix: "ca", values: ["call-1"] });
  assert.deepEqual(await forced("/queue cl"), { prefix: "cl", values: ["clear"] });
  assert.deepEqual(await forced("/queue clear"), { prefix: "clear", values: ["clear"] });
  assert.deepEqual(await forced("/queue "), { prefix: "", values: ["add", "clear", "drop", "edit", "top"] });
  assert.deepEqual(await forced("/mode "), { prefix: "", values: ["steer", "queue"] });
  assert.deepEqual(await forced("/steer mo"), { prefix: "mo", values: ["mode"] });
  assert.deepEqual(await forced("/tools l"), { prefix: "l", values: ["last", "latest"] });
  assert.equal(await forced("look at /tmp/fi"), null);  // anything else still goes to path completion
  assert.equal(await forced("/login "), null);  // a command without argument completions too

  // ── g6 (6): /help and the command list name the new commands and keys ──
  const names = Array.from(q.editor.autocomplete.commands, (c) => c.name);
  for (const name of ["steer", "mode", "queue", "paste-image", "approve"]) assert(names.includes(name), name);
  q.editor.onSubmit("/help");
  const help = q.transcript.children.at(-1).text;
  assert.doesNotMatch(help, /Alt\+/);
  for (const word of ["/steer <text>", "/steer --cancel <text>", "/steer mode", "工具调用完成", "/queue add <text>",
    "/paste-image", "Shift+Tab", "Ctrl+G", "Ctrl+V", "/approve [<id>|last]"]) {
    assert(help.includes(word), word);
  }
  for (const width of [20, 40, 80]) widthsOk("help", q.transcript.children.at(-1).render(width), width);
}

// ── g6 (2): live helper progress in the loader line ──
{
  const h = await launch();
  h.reply("init", { snapshot: { session_id: "s1", busy: false } });
  h.reply("turn_start", { origin: "principal", text: "scan the repo" });
  const loader = () => h.activity.children[0].message;
  h.reply("tool_call", { session_id: "s1", role: "coordinator", tool_call_id: "c1", name: "hansa_helper",
    args: { role: "scout", prompt: "find it" } });
  h.reply("tool_call", { session_id: "h1", role: "helper:scout", tool_call_id: "x1", name: "list_dir" });
  h.reply("tool_call_update", { session_id: "h1", role: "helper:scout", tool_call_id: "x1", status: "completed" });
  h.reply("tool_call", { session_id: "h1", role: "helper:scout", tool_call_id: "x2", name: "batch_search" });
  assert.match(loader(), /执行工具 · hansa_helper/);  // the coordinator's own activity stays
  assert.match(loader(), /\[helper:scout\] step 2 · batch_search · \d+s/);
  assert.match(loader(), /Esc 取消$/);
  h.reply("tool_call_update", { session_id: "h1", role: "helper:scout", tool_call_id: "x2", status: "completed" });
  assert.match(loader(), /\[helper:scout\] step 2 · \d+s/);
  assert.match(loader(), /执行工具 · hansa_helper/);  // a helper's tool ending does not end the coordinator's
  h.reply("thought_chunk", { session_id: "h1", role: "helper:scout", text: "hmm" });
  assert.match(loader(), /\[helper:scout\] step 2 · 思考中/);
  h.reply("stall_warning", { session_id: "h1", role: "helper:scout", elapsed_sec: 31.6, context_used: 10 });
  assert.match(loader(), /静默 32s/);
  // a second helper shows alongside
  h.reply("tool_call", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y1", name: "read_file" });
  assert.match(loader(), /\[helper:scout\].*\[helper:reviewer\] step 1 · read_file/);
  // the coordinator's hansa_helper call for scout completes: scout's progress goes, reviewer's stays
  h.reply("tool_call_update", { session_id: "s1", role: "coordinator", tool_call_id: "c1", status: "completed" });
  assert.doesNotMatch(loader(), /helper:scout/);
  assert.match(loader(), /helper:reviewer/);
  // overlapping calls: ending one leaves the other shown; an in-progress title replaces the name
  h.reply("tool_call", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y2", name: "batch_search" });
  assert.match(loader(), /\[helper:reviewer\] step 2 · batch_search/);
  h.reply("tool_call_update", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y1", status: "completed" });
  assert.match(loader(), /\[helper:reviewer\] step 2 · batch_search/);
  h.reply("tool_call_update", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y2", status: "in_progress",
    title: "Search workspace" });
  assert.match(loader(), /\[helper:reviewer\] step 2 · Search workspace · \d+s/);
  h.reply("tool_call", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y3", name: "view_file" });
  assert.match(loader(), /step 3 · view_file/);  // the newest running call is the one shown
  h.reply("tool_call_update", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y3", status: "failed" });
  assert.match(loader(), /step 3 · Search workspace/);  // back to the one still running
  h.reply("tool_call_update", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y2", status: "completed" });
  assert.match(loader(), /\[helper:reviewer\] step 3 · \d+s/);
  h.reply("tool_call", { session_id: "h2", role: "helper:reviewer", tool_call_id: "y4", name: "grep_search" });
  // turn_end clears foreground helpers: a later busy snapshot (a /compact, say) shows none of them
  h.reply("turn_end", {});
  assert.equal(h.activity.children.length, 0);
  h.reply("status", { snapshot: { session_id: "s1", busy: true } });
  assert.equal(h.activity.children.length, 1);
  assert.doesNotMatch(loader(), /helper:/);
  h.reply("status", { snapshot: { session_id: "s1", busy: false } });
  h.reply("turn_start", { origin: "principal", text: "again" });
  assert.doesNotMatch(loader(), /helper:/);
  // helper thoughts never replace the coordinator's thought snippet
  h.reply("thought_chunk", { role: "coordinator", text: "planning the fix" });
  h.reply("thought_chunk", { role: "helper:operator", text: "helper musing" });
  assert.match(loader(), /思考中 · planning the fix/);
  assert.doesNotMatch(loader(), /helper musing/);
  assert.match(loader(), /\[helper:operator\] step 0 · 思考中/);
  // an MCP-prefixed call without a role clears the single legacy foreground helper when it ends
  h.reply("tool_call", { session_id: "s1", role: "coordinator", tool_call_id: "c2", name: "mcp_hansa_hansa_helper", args: {} });
  h.reply("tool_call_update", { session_id: "s1", role: "coordinator", tool_call_id: "c2", status: "failed" });
  assert.doesNotMatch(loader(), /helper:/);
  // the pure formatter
  const now = 1_000_000;
  assert.equal(m.formatHelperProgress({ role: "helper:scout", steps: 4, tool: "batch_search", startedAt: now - 18_400 }, now),
    "[helper:scout] step 4 · batch_search · 18s");
  assert.equal(m.helperToolRole({ role: "coordinator", name: "hansa_helper", title: "", args: { role: "Reviewer" } }),
    "helper:reviewer");
  assert.equal(m.helperToolRole({ role: "coordinator", name: "run_command", title: "", args: {} }), null);
  assert.equal(m.helperToolRole({ role: "helper:scout", name: "hansa_helper", title: "", args: {} }), null);
}

function checkHelperWidths(app, label) {
  const components = [app.screen.children[0], ...app.transcript.children, ...app.activity.children,
    app.screen.children.at(-1)];
  for (let width = 20; width <= 120; width++) {
    for (const component of components) {
      if (component.render) widthsOk(label, component.render(width), width);
    }
  }
}

// A foreground helper with a run ID clears on the coordinator's completion, before any status frame.
{
  const app = await launch();
  app.reply("init", { snapshot: { busy: false } });
  app.reply("turn_start", { origin: "principal", text: "Find the configuration loader" });
  app.reply("tool_call", { role: "coordinator", tool_call_id: "c1", name: "hansa_helper", args: { role: "scout" } });
  app.reply("tool_call", { role: "helper:scout", run_id: "fg1", name: "read_file" });
  const activity = () => app.activity.children[0].message;
  assert.match(activity(), /\[helper:scout\] step 1 · read_file/);
  app.reply("tool_call_update", { role: "coordinator", tool_call_id: "c1", status: "completed" });
  assert.doesNotMatch(activity(), /helper:scout|read_file/);
  assert.match(activity(), /Esc 取消/);
  checkHelperWidths(app, "single foreground helper finished");
}

// ── g10: concurrent runs show independent progress without interrupting coordinator Markdown ──
{
  const app = await launch();
  app.reply("init", { snapshot: { busy: false } });
  app.reply("turn_start", { origin: "principal", text: "Search for both entry points" });
  for (const id of ["c1", "c2"]) {
    app.reply("tool_call", { role: "coordinator", tool_call_id: id, name: "hansa_helper", args: { role: "scout" } });
  }
  const first = { role: "helper:scout", session_id: "h", run_id: "first", tool_call_id: "search" };
  const second = { ...first, run_id: "second" };
  const markdown = (text) => app.reply("text_chunk", { role: "coordinator", text });
  const activity = () => app.activity.children[0].message;
  markdown("I found **two");
  const children = app.transcript.children.slice();
  app.reply("helper_started", { role: "scout", run_id: first.run_id });
  app.reply("tool_call", { ...first, name: "list_dir" });
  app.reply("tool_call", { ...second, name: "read_file" });
  app.reply("tool_call_update", { ...first, session_id: undefined, status: "completed", output_preview: "helper-only output" });
  assert.doesNotMatch(activity(), /list_dir/);
  assert.match(activity(), /step 1 · read_file/);
  app.reply("tool_call", { ...first, tool_call_id: "search2", name: "batch_search" });
  // A tool update can arrive without a start. It still updates the right helper and stays off the transcript.
  app.reply("tool_call_update", { ...second, tool_call_id: "extra", status: "in_progress", title: "Read notes" });
  markdown(" entry points**.");
  assert.deepEqual(app.transcript.children, children);
  assert.equal(children.at(-1).text, "I found **two entry points**.");
  assert.match(activity(), /\[helper:scout#1\] step 2 · batch_search/);
  assert.match(activity(), /\[helper:scout#2\] step 1 · Read notes/);
  const blocks = children.filter((b) => b instanceof app.mod.ToolCallBlock);
  assert.deepEqual(blocks.map((b) => b.name), ["hansa_helper", "hansa_helper"]);
  checkHelperWidths(app, "concurrent helpers");

  app.reply("tool_call_update", { role: "coordinator", tool_call_id: "c1", status: "completed" });
  assert.equal(blocks[0].status, "completed");
  assert.equal(blocks[1].status, "in_progress");
  assert.match(activity(), /\[helper:scout#1\] step 2 · batch_search/);
  assert.match(activity(), /\[helper:scout#2\] step 1 · Read notes/);
  app.reply("status", { snapshot: { busy: true, active_helpers: [{ role: "scout", run_id: "second" }] } });
  assert.doesNotMatch(activity(), /batch_search/);
  assert.match(activity(), /\[helper:scout\] step 1 · Read notes/);
  // Older frames can still distinguish concurrent helpers by their sessions.
  app.reply("helper_done", second);
  for (const [session_id, name] of [["h1", "list_dir"], ["h2", "read_file"]]) {
    app.reply("tool_call", { role: "helper:scout", session_id, name });
  }
  assert.match(activity(), /\[helper:scout#1\] step 1 · list_dir/);
  assert.match(activity(), /\[helper:scout#2\] step 1 · read_file/);
  app.reply("tool_call_update", { role: "coordinator", tool_call_id: "c2", status: "canceled" });
  assert.doesNotMatch(activity(), /helper:scout/);
  assert.equal(app.transcript.children.length, children.length);
}

// ── g10: background work stays visible across turns and keeps the idle editor available ──
{
  const app = await launch();
  app.reply("init", { snapshot: { busy: false } });
  app.reply("turn_start", { origin: "principal", text: "Check the test coverage in the background" });
  const background = { role: "scout", run_id: "bg1", background: true };
  const activity = () => app.activity.children[0].message;
  app.reply("tool_call", { role: "coordinator", tool_call_id: "c1", name: "hansa_helper",
    args: { role: "scout", background: true } });
  app.reply("helper_started", background);
  app.reply("tool_call", { ...background, role: "helper:scout", tool_call_id: "x", name: "batch_search" });
  app.reply("tool_call", { role: "coordinator", tool_call_id: "c2", name: "hansa_helper", args: { role: "scout" } });
  app.reply("tool_call", { role: "helper:scout", run_id: "fg1", name: "read_file" });
  app.reply("tool_call_update", { role: "coordinator", tool_call_id: "c1", status: "completed" });
  assert.match(activity(), /read_file/);
  app.reply("tool_call_update", { role: "coordinator", tool_call_id: "c2", status: "error" });
  assert.doesNotMatch(activity(), /read_file/);
  assert.match(activity(), /\[helper:scout\] step 1 · batch_search/);
  app.reply("turn_end", {});
  assert.match(activity(), /后台助手运行中.*\[helper:scout\] step 1 · batch_search/);
  assert.doesNotMatch(activity(), /Esc 取消|read_file/);
  const before = app.sent.length;
  app.screen.input("escape");
  app.editor.onSubmit("New question while the scout works");
  assert.deepEqual(app.sent.slice(before), [{ type: "prompt", text: "New question while the scout works" }]);
  app.reply("turn_start", { origin: "principal", text: "New question while the scout works" });
  assert.match(activity(), /step 1 · batch_search/);
  app.reply("status", { snapshot: { busy: false, active_helpers: [background] } });
  assert.match(activity(), /后台助手运行中.*step 1 · batch_search/);
  assert.match(plain(app.screen.children.at(-1).render(120).join("\n")), /helpers:scout\(bg\)/);

  const other = { ...background, run_id: "bg2" };
  app.reply("helper_started", other);
  app.reply("tool_call_update", { ...other, role: "helper:scout", tool_call_id: "y", title: "Index documents" });
  assert.match(activity(), /\[helper:scout#1\] step 1 · batch_search/);
  assert.match(activity(), /\[helper:scout#2\] step 0 · Index documents/);
  checkHelperWidths(app, "idle background helpers");
  const transcriptLength = app.transcript.children.length;
  app.reply("helper_done", other);
  assert.doesNotMatch(activity(), /Index documents/);
  assert.match(activity(), /step 1 · batch_search/);
  app.reply("helper_done", background);
  assert.equal(app.activity.children.length, 0);
  assert.equal(app.transcript.children.length, transcriptLength);  // the inbox wakeup will show the result

  // A snapshot can restore a missed start or clear a missed done. An omitted list gives no new information.
  app.reply("status", { snapshot: { busy: false, active_helpers: [background] } });
  assert.match(activity(), /后台助手运行中.*\[helper:scout\] step 0/);
  app.reply("status", { snapshot: { busy: false } });
  assert.match(activity(), /后台助手运行中/);
  app.reply("status", { snapshot: { busy: false, active_helpers: [] } });
  assert.equal(app.activity.children.length, 0);

  app.reply("helper_started", { role: "operator", background: true });
  app.reply("tool_call", { role: "helper:operator", name: "inspect" });
  assert.match(activity(), /\[helper:operator\] step 1 · inspect/);
  app.reply("helper_done", { role: "operator" });
  assert.equal(app.activity.children.length, 0);
}

// the picker shows, for the selected challenge, its risk, ID, tool, command preview and cwd at every width
function checkApprovePicker(overlay, previewWord, cwd, reason = "") {
  for (let width = 20; width <= 120; width++) {
    const rows = overlay.render(width);
    widthsOk("approve picker", rows, width);
    const text = plain(rows.join("\n"));
    const selected = rows.map(plain).find((r) => r.includes("→ "));
    assert(selected, `selected row at ${width}`);
    assert.match(selected, /→ \[(high|medium|low|critical)\]/, `risk badge on the selected row at ${width}: ${selected}`);
    // the cwd has a row of its own, after the preview, and is complete once the wrapped rows are joined
    const detail = rows.map(plain).map((r) => r.replace(/^[│\s]+|[│\s]+$/g, ""));
    const cwdAt = detail.findIndex((r) => /^cwd( |$)/.test(r));
    assert(cwdAt > 0, `a cwd row at ${width}:\n${text}`);
    const hint = detail.slice(cwdAt + 1).join(" ").replace(/\s+/g, " ");
    assert.match(hint, /d 忽\s*略/, `dismiss hint at ${width}: ${hint}`);
    if (reason) assert(detail.some((row) => /^原因 /.test(row)), `reason label at ${width}`);
    if (width >= 80) {
      assert(detail.slice(cwdAt).join("").replace(/\s+/g, "").includes(`cwd${cwd}`.replace(/\s+/g, "")), `whole cwd at ${width}`);
      assert(text.includes(previewWord), `preview at ${width}`);
      assert(text.includes(reason), `reason at ${width}`);
      const id = overlay.list.getSelectedItem().value;
      assert(text.replace(/[│\s]+/g, "").includes(`ID${id}`), `full ID at ${width}`);
    }
  }
}

// ── g6 (4): bare /approve opens a picker of the pending challenges ──
{
  const a = await launch();
  a.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: [] } });
  a.editor.onSubmit("/approve");
  assert.equal(a.screen.overlay ?? null, null);
  assert.match(a.transcript.children.at(-1).text, /没有待处理的拒绝挑战/);
  assert.equal(a.sent.filter((f) => f.type === "slash").length, 0);
  const challenges = [
    { tool_call_id: "call-older-0001", challenge: "c1", tool_name: "run_command", risk: "medium", role: "coordinator",
      args: { CommandLine: "npm publish --dry-run" }, cwd: "/desk/repo", created_at: 1 },
    { tool_call_id: "call-python-03", challenge: "c3", tool_name: "run_command", risk: "low", role: "coordinator",
      args: { CommandLine: `python3 -m unittest ${"tests.test_module_with_a_long_name ".repeat(4)}-v` },
      cwd: "/Users/someone/work/a/really/deep/desk/root/path/repo", created_at: 1.5 },
    { tool_call_id: "call-newer-0002", challenge: "c2", tool_name: "write_file", risk: "high", role: "helper:operator",
      args: { _preview: "{\"Path\": \"/desk/notes.md\", \"Content\": \"[REDACTED]\"}", _truncated: true },
      cwd: `/desk/${longCjk}`, created_at: 2 },
  ];
  a.reply("status", { snapshot: { session_id: "s1", busy: false, challenges } });
  a.editor.onSubmit("/approve");
  const overlay = a.screen.overlay;
  assert(overlay, "the picker opened");
  const items = overlay.list.items;
  assert.equal(items.length, 3);
  assert.equal(items[0].value, "call-newer-0002");  // newest first
  assert.equal(items[0].label, "[high] call-newer write_file");  // the risk first: it survives a 20-column pane
  checkApprovePicker(overlay, "notes.md", `/desk/${longCjk}`);
  overlay.list.setSelectedIndex(2);
  const older = plain(overlay.render(120).join("\n"));
  assert.match(older, /命令 npm publish --dry-run/);
  assert.match(older, /cwd \/desk\/repo/);
  assert.match(older, /\[medium\] coordinator/);
  // an ordinary long test command at 120 columns never pushes the cwd out of view
  overlay.list.setSelectedIndex(1);
  checkApprovePicker(overlay, "python3 -m unittest", "/Users/someone/work/a/really/deep/desk/root/path/repo");
  // Enter asks the host for the challenge's full text; y grants it once read, by the challenge's own ID
  let sentBefore = a.sent.length;
  overlay.list.onSelect(items[2]);
  assert.deepEqual(a.sent.slice(sentBefore), [{ type: "approval_detail", id: "c1" }]);
  assert(a.screen.overlay instanceof a.mod.FramedOverlay && a.screen.overlay.list instanceof a.mod.ApprovalConfirmView);
  a.reply("approval_detail", { id: "c1", ok: true, text: "[approval] call-older-0001 · coordinator · medium · run_command" });
  a.screen.overlay.render(120);
  a.press("y");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approve c1" });
  assert.equal(a.screen.overlay, null);
  // Esc closes it without sending
  a.editor.onSubmit("/approve");
  const before = a.sent.length;
  a.screen.overlay.list.onCancel();
  assert.equal(a.screen.overlay, null);
  assert.equal(a.sent.length, before);
  assert.equal(a.press("alt+a")?.consume, true);
  a.screen.overlay.list.setSelectedIndex(1);
  a.press("d");
  assert.equal(a.screen.overlay, null);
  assert.deepEqual(a.sent.slice(before), [{ type: "slash", line: "/approval dismiss c3" }]);
  // with an id it goes straight to the host; "last" goes as the ID of the challenge shown as the newest
  a.editor.onSubmit("/approve call-older-0001");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approve call-older-0001" });
  a.editor.onSubmit("/approve last");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approve c2" });
  // tab completion offers "last" ahead of the pending ids
  const approve = a.editor.autocomplete.commands.find((c) => c.name === "approve");
  assert.deepEqual(Array.from(approve.getArgumentCompletions(""), (i) => i.value),
    ["last", "call-older-0001", "call-python-03", "call-newer-0002"]);
  assert.deepEqual(Array.from(approve.getArgumentCompletions("l"), (i) => i.value), ["last"]);
  assert.deepEqual(Array.from(approve.getArgumentCompletions("call-n"), (i) => i.value), ["call-newer-0002"]);
  // the picker grants and dismisses by the challenge's own ID: one listed without it is not offered
  a.reply("status", { snapshot: { session_id: "s1", busy: false, challenges: [{ tool_call_id: "call-bare", risk: "high" }] } });
  const sentBare = a.sent.length;
  a.editor.onSubmit("/approve");
  assert.equal(a.screen.overlay, null);
  assert.match(a.transcript.children.at(-1).text, /当前没有待处理的拒绝挑战/);
  assert.equal(a.sent.length, sentBare);
}

// ── "/approve last" sends the ID of the challenge shown as the newest when Enter is pressed, never the word ──
{
  const a = await launch();
  a.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: [] } });
  const before = a.sent.length;
  for (const line of ["/approve last", "/approve LAST", "/approval dismiss last", "/approve dismiss last"]) {
    a.editor.onSubmit(line);
    assert.match(a.transcript.children.at(-1).text, /没有显示中的拒绝挑战/, line);
  }
  assert.equal(a.sent.length, before, "nothing is sent while no challenge is shown");
  const shown = { tool_call_id: "call-shown", challenge: "uuid-shown", tool_name: "run_command", risk: "high", created_at: 5 };
  const helper = { tool_call_id: "call-helper", challenge: "uuid-helper", tool_name: "write_file", risk: "low", created_at: 4 };
  a.reply("status", { snapshot: { session_id: "s1", busy: true, challenges: [shown, helper] } });
  a.editor.onSubmit("/approve last");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approve uuid-shown" });
  // one that arrives after Enter is not named by the frame already sent; the next "last" names it
  const later = { tool_call_id: "call-later", challenge: "uuid-later", tool_name: "run_command", risk: "high", created_at: 6 };
  a.reply("approval_challenge", later);
  a.reply("status", { snapshot: { session_id: "s1", busy: true, challenges: [shown, helper, later] } });
  assert.equal(a.sent.filter((f) => f.type === "slash" && f.line.includes("uuid-later")).length, 0);
  a.editor.onSubmit("/approval dismiss last");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approval dismiss uuid-later" });
  a.editor.onSubmit("/approve dismiss Last");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approve dismiss uuid-later" });
  // without dates the newest is the last listed; one without its own challenge ID is never named (a tool call ID can
  // come back after /clear), so with only such challenges listed "last" is refused
  a.reply("status", { snapshot: { challenges: [{ tool_call_id: "x1", challenge: "uuid-x1" }, { tool_call_id: "x2" }] } });
  a.editor.onSubmit("/approve last");
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approve uuid-x1" });
  a.reply("status", { snapshot: { challenges: [{ tool_call_id: "x1" }, { tool_call_id: "x2", challenge: "" }] } });
  const beforeIdless = a.sent.length;
  a.editor.onSubmit("/approve last");
  assert.equal(a.sent.length, beforeIdless, "no challenge ID listed: nothing sent");
  assert.match(a.transcript.children.at(-1).text, /没有显示中的拒绝挑战/);
  assert.equal(m.newestChallenge([{ tool_call_id: "x9", created_at: 9 }, { challenge: "uuid-1", created_at: 1 }]).challenge,
    "uuid-1");
  a.editor.onSubmit("/approval last");  // not a grant: as typed
  assert.deepEqual(a.sent.at(-1), { type: "slash", line: "/approval last" });
  assert.equal(a.sent.filter((f) => f.type === "slash" && /^\/approv\w*(\s+dismiss)?\s+last$/i.test(f.line)
    && !/^\/approval last$/.test(f.line)).length, 0, "the word last never reaches the host as a grant");
  assert.equal(m.newestChallenge([]), null);
}

// ── the approve picker shows the chosen challenge's arguments in full, and grants only on a second, explicit y ──
// the rows inside the frame of the confirmation (between the subtitle and the footer rule)
function confirmRows(overlay, width) {
  const rows = overlay.render(width).map(plain);
  widthsOk("approve confirmation", rows, width);
  const ruleAt = rows.findIndex((r) => r.startsWith("├"));
  return rows.slice(2, ruleAt).map((r) => r.replace(/^│ /, "").replace(/ ?│$/, ""));
}
// every row of the confirmation's text, scrolling with PgDn until its end
function readWholeConfirmation(app, width) {
  const view = app.screen.overlay.list;
  const seen = [];
  for (let guard = 0; guard < 500; guard += 1) {
    const rows = confirmRows(app.screen.overlay, width);
    const content = view.maxOffset > 0 ? rows.slice(0, view.page) : rows;  // less the row saying where this is
    content.forEach((r, i) => { seen[view.offset + i] = r; });
    if (view.offset >= view.maxOffset) break;
    app.press("pageDown");
  }
  return seen;
}
{
  const longCommand = `python3 -m unittest ${"tests.test_module_with_a_long_name ".repeat(8)}-v && echo TAIL-OF-THE-COMMAND`;
  assert(longCommand.length > 140);
  const hostText = [
    "[approval] call-long · coordinator · high · run_command",
    "  cwd: \"/desk/repo\"",
    "  why: needs a look",
    "  args (2):",
    `    "CommandLine": ${JSON.stringify(longCommand)}`,
    "    \"Cwd\": \"/desk/second-argument\"",
  ].join("\n");
  const challenge = { tool_call_id: "call-long", challenge: "uuid-long", tool_name: "run_command", risk: "high",
    role: "coordinator", args: { CommandLine: longCommand, Cwd: "/desk/second-argument" }, cwd: "/desk/repo",
    reason: "needs a look", created_at: 1 };
  for (const [rows, width] of [[undefined, 100], [24, 96], [12, 64], [12, 20]]) {
    const a = await launch({ terminalRows: rows });
    a.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: [challenge] } });
    a.editor.onSubmit("/approve");
    const slashes = () => a.sent.filter((f) => f.type === "slash");
    a.press("enter");
    assert.deepEqual(a.sent.at(-1), { type: "approval_detail", id: "uuid-long" });
    const view = a.screen.overlay.list;
    assert(view instanceof a.mod.ApprovalConfirmView, "Enter opens the confirmation, it grants nothing");
    assert.match(confirmRows(a.screen.overlay, width).join(""), /正在读取完整参数/);
    a.press("y");  // nothing to grant before the text arrives
    a.reply("approval_detail", { id: "uuid-other", ok: true, text: "[approval] someone else's challenge" });
    assert.equal(view.status, "loading", "a reply for another challenge is ignored");
    a.reply("approval_detail", { id: "uuid-long", ok: true, text: hostText });
    a.press("enter");  // a second Enter never grants
    if (rows === 12) {
      confirmRows(a.screen.overlay, width);
      a.press("y");  // its end not yet on screen
      assert.match(confirmRows(a.screen.overlay, width).join(""), /先滚到末尾/);
      a.press("pageDown");
      a.press("up");
      a.press("home");
      assert.equal(view.offset, 0);
    }
    assert.equal(slashes().length, 0, `nothing granted before the confirmation at ${rows}x${width}`);
    const whole = readWholeConfirmation(a, width);
    // every argument in full, the long one's tail and the second one included, in the host's own words
    assert.equal(whole.join("").replace(/\s+/g, ""), hostText.replace(/\s+/g, ""), `${rows}x${width}`);
    if (rows === 12) assert(view.maxOffset > 0, `the text scrolls at ${rows}x${width}`);
    a.press("y");
    assert.deepEqual(slashes(), [{ type: "slash", line: "/approve uuid-long" }]);
    assert.equal(a.screen.overlay, null);
  }
  // Esc grants nothing, before or after the text; a challenge gone meanwhile cannot be granted
  const a = await launch({ terminalRows: 24 });
  a.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: [challenge] } });
  for (const reply of [null, { ok: true, text: hostText }, { ok: false, text: "" }]) {
    a.editor.onSubmit("/approve");
    a.press("enter");
    if (reply) a.reply("approval_detail", { id: "uuid-long", ...reply });
    confirmRows(a.screen.overlay, 96);
    if (reply && !reply.ok) {
      assert.match(confirmRows(a.screen.overlay, 96).join(""), /已不在待处理列表中/);
      a.press("y");
      assert(a.screen.overlay, "y does nothing for a challenge that is gone");
    }
    a.press("escape");
    assert.equal(a.screen.overlay, null);
  }
  a.reply("approval_detail", { id: "uuid-long", ok: true, text: hostText });  // too late: no confirmation open
  assert.equal(a.screen.overlay, null);
  assert.equal(a.sent.filter((f) => f.type === "slash").length, 0, "Esc grants nothing");
  // control and text-direction characters never reach the screen: each shows as a visible escape, never removed, so
  // two values that differ only by one never look the same
  const v = new m.ApprovalConfirmView();
  v.setDetail(true, "a\u202eb\x1b[2Jc\u2066d\u200b\u2028e\x9bf\ng\th\u{e0041}\ud800");
  const drawn = v.render(80).join("\n");
  assert.doesNotMatch(drawn.replace(/\n/g, ""), /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u);
  assert.equal(drawn,
    "a\\u202eb\\u001b[2Jc\\u2066d\\u200b\\u2028e\\u009bf\ng\\u0009h\\U000e0041\\ud800");
  const plainView = new m.ApprovalConfirmView();
  plainView.setDetail(true, "    \"Path\": \"/desk/ab\"");
  const markedView = new m.ApprovalConfirmView();
  markedView.setDetail(true, "    \"Path\": \"/desk/a\u200bb\"");
  assert.notEqual(plain(markedView.render(80).join("\n")), plain(plainView.render(80).join("\n")));
}

// ── the confirmation refuses y while the host's text says some argument values were nested too deep to show ──
{
  const nestedText = [
    "[approval] call-deep \u00b7 coordinator \u00b7 high \u00b7 run_command",
    "  cwd: \"/desk\"",
    "  why: deep",
    "  args (1):",
    "    \"Payload\": {\"a\": {\"b\": \"[nested value omitted]\"}}",
    "  note: nesting cut: 1 value(s) nested deeper than 12 levels are not shown.",
  ].join("\n");
  const challenge = { tool_call_id: "call-deep", challenge: "uuid-deep", tool_name: "run_command", risk: "high",
    role: "coordinator", args: { Payload: "{}" }, cwd: "/desk", created_at: 1 };
  for (const rows of [undefined, 10]) {
    const a = await launch({ terminalRows: rows });
    a.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: [challenge] } });
    a.editor.onSubmit("/approve");
    a.press("enter");
    a.reply("approval_detail", { id: "uuid-deep", ok: true, text: nestedText });
    const view = a.screen.overlay.list;
    assert.match(confirmRows(a.screen.overlay, 96).join(""), /\u5d4c\u5957\u8fc7\u6df1\uff0c\u672a\u663e\u793a/, "said at the top");
    const footer = a.screen.overlay.render(96).map(plain).slice(-3).join("");
    assert.match(footer, /\u4e0d\u80fd\u5728\u6b64\u653e\u884c/);
    assert.doesNotMatch(footer, /y \u5141\u8bb8/, "the footer offers no y");
    a.press("end");
    confirmRows(a.screen.overlay, 96);
    a.press("y");
    assert.equal(a.sent.filter((f) => f.type === "slash").length, 0, `y refused (${rows} rows)`);
    assert(a.screen.overlay, "the confirmation stays open");
    assert(view.refused);
    assert.match(confirmRows(a.screen.overlay, 96).join(""), /\u4e0d\u80fd\u653e\u884c\uff1a\u6709\u503c\u5d4c\u5957\u8fc7\u6df1\u672a\u663e\u793a/);
    a.press("escape");
    assert.equal(a.screen.overlay, null);
    assert.equal(a.sent.filter((f) => f.type === "slash").length, 0);
  }
  // the words inside an argument value are not the host's note: y grants as usual
  const lookalike = new m.ApprovalConfirmView();
  lookalike.setDetail(true, "  args (1):\n    \"Note\": \"  note: nesting cut: not really\"");
  lookalike.render(80);
  let granted = 0;
  lookalike.onConfirm = () => { granted += 1; };
  lookalike.handleInput("y");
  assert.equal(granted, 1);
}

// ── t0144: in a 120x24 terminal with many challenges the picker fits its maxHeight, the selected cwd included ──
const manyChallenges = Array.from({ length: 9 }, (_, i) => ({
  tool_call_id: `toolu_${String(i).padStart(2, "0")}_challenge_id_long`, challenge: `c${i}`, tool_name: "run_command",
  risk: ["low", "medium", "high"][i % 3], role: i % 2 ? "helper:operator" : "coordinator",
  args: { CommandLine: `python3 -m unittest ${"tests.test_module_with_a_long_name ".repeat(6)}-v # ${i}` },
  reason: `需要确认 #${i} ${longCjk}`,
  cwd: `/Users/someone/work/desk/worktrees/a/very/deep/repository/folder/number-${i}/sub`, created_at: i,
}));
// What the TUI shows of the picker in a cols x rows terminal: rendered at the overlay's width, cut at its maxHeight.
function checkPickerFits(app, cols, rows) {
  const opts = app.screen.overlayOptions;
  const pct = Number(/^(\d+)%$/.exec(opts.maxHeight)?.[1]);
  assert(pct > 0, `maxHeight is a share of the terminal: ${opts.maxHeight}`);
  const maxHeight = Math.floor((rows * pct) / 100);
  const width = Math.max(1, Math.min(cols, Math.max(Math.floor((cols * Number(/^(\d+)%$/.exec(opts.width)[1])) / 100),
    opts.minWidth ?? 0)));
  const list = app.screen.overlay.list;
  for (const index of [0, 4, manyChallenges.length - 1]) {
    list.setSelectedIndex(index);
    const lines = app.screen.overlay.render(width);
    widthsOk(`picker ${cols}x${rows}`, lines, width);
    assert(lines.length <= maxHeight, `picker ${cols}x${rows} is ${lines.length} rows, cut at ${maxHeight}`);
    const shown = lines.slice(0, maxHeight).map(plain);
    assert.match(shown.at(-1), /╰─*╯/, `the frame closes inside ${maxHeight} rows`);
    const detail = shown.map((r) => r.replace(/^[│\s]+|[│\s]+$/g, ""));
    const cwdAt = detail.findIndex((r) => /^cwd( |$)/.test(r));
    assert(cwdAt > 0, `cwd row shown at ${cols}x${rows}, selection ${index}:\n${shown.join("\n")}`);
    assert(detail.some((row) => /^原因 /.test(row)), `reason shown at ${cols}x${rows}`);
    assert.match(detail.slice(cwdAt + 1).join(" ").replace(/\s+/g, " "), /d 忽\s*略/);
    const selected = shown.find((r) => r.includes("→ "));
    assert.match(selected, /→ \[(low|medium|high)\]/, `risk badge on the selected row at ${cols}x${rows}`);
    if (cols >= 120) {
      const item = list.getSelectedItem();
      const cwd = item.details.cwd;
      assert(detail.slice(cwdAt).join("").includes(`cwd ${cwd}`), `whole cwd at ${cols}x${rows}: ${detail[cwdAt]}`);
      assert(detail.join("").includes(`ID ${item.value}`), `full ID at ${cols}x${rows}`);
      assert(shown.join("\n").includes("python3 -m unittest"), `command preview at ${cols}x${rows}`);
      // all of the challenges that fit are listed, the list scrolls for the rest
      if (rows >= 24) assert(shown.filter((r) => /^│ [→ ] \[\w+\] toolu_/.test(r)).length >= 4, `list rows at ${cols}x${rows}`);
    }
  }
}
for (const [cols, rows] of [[120, 24], [120, 32], [80, 24], [40, 24], [20, 24], [120, 16], [40, 16], [20, 16]]) {
  const p = await launch({ terminalRows: rows });
  p.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: manyChallenges } });
  p.editor.onSubmit("/approve");
  assert(p.screen.overlay, `picker opened at ${cols}x${rows}`);
  checkPickerFits(p, cols, rows);
}
{
  // without a known terminal height nothing is cut: all eight shown, the full details below
  const p = await launch();
  p.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: manyChallenges } });
  p.editor.onSubmit("/approve");
  const rowsShown = p.screen.overlay.render(96).map(plain).filter((r) => /^│ [→ ] \[\w+\] toolu_/.test(r));
  assert.equal(rowsShown.length, 8);
}

async function checkDisconnect({ realComponents = false } = {}) {
  const useReal = realComponents && real;
  const enter = useReal ? "\r" : "enter";
  const ctrlC = useReal ? "\x03" : "ctrl+c";
  for (const [event, reason, exitKey] of [
    ["end", "协调席连接已关闭", enter],
    ["error", "read ECONNRESET", "q"],
    ["end", "协调席连接已关闭", ctrlC],
  ]) {
    const app = await launch({ realComponents });
    app.reply("init", { snapshot: { busy: true, challenges: [{}] } });
    const footer = app.screen.children.at(-1);
    assert.match(footer.render(120)[1], /待批:1/);
    assert.match(app.inputHint.render(120)[0], /Ctrl\+O 工具 · \/help · \/quit/);
    app.editor.onSubmit("/effort");
    app.editor.setText("unsent draft");
    assert(app.screen.overlay);
    assert(app.activity.children.length > 0);
    const before = app.sent.length;
    if (event === "error") app.socket.emit("error", new Error(reason));
    else app.socket.emit("end");
    app.socket.emit("end");  // the first disconnect owns the notice
    assert.equal(app.screen.overlay, null);
    assert.equal(app.activity.children.length, 0);
    assert.equal(app.exitCodes.length, 0);
    assert.equal(app.screen.stops, undefined);
    assert.doesNotMatch(footer.render(120)[1], /待批:/);
    assert.match(app.inputHint.render(120)[0], /\x1b\[2mEnter\/q\/Ctrl\+C 退出\x1b\[0m/);
    for (let width = 20; width <= 120; width++) {
      const lines = footer.render(width);
      assert.equal(lines.length, 2);
      widthsOk("disconnected footer", lines, width);
    }
    const notices = app.transcript.children.filter((child) => plain(child.badge || "") === "[disconnected]");
    assert.equal(notices.length, 1);
    const [notice] = notices;
    for (const word of [reason, "hansa coordinator --continue", "hansa up", "Enter", "Ctrl+C"]) {
      assert(notice.text.includes(word), word);
    }
    for (let width = 20; width <= 120; width++) widthsOk("disconnect notice", notice.render(width), width);
    app.editor.onSubmit("discard this send");
    app.press("x");
    app.press("\n");
    app.reply("status", { snapshot: { busy: true } });
    assert.equal(app.activity.children.length, 0);
    assert.equal(app.editor.getText(), "unsent draft");
    assert.equal(app.exitCodes.length, 0);
    app.press(exitKey);
    assert.deepEqual(app.exitCodes, [0]);
    assert.equal(app.screen.stops, 1);
    assert.equal(app.sent.length, before);
  }

  const app = await launch({ realComponents });
  app.reply("shutdown");
  app.socket.emit("end");
  app.socket.emit("error", new Error("closed"));
  assert.deepEqual(app.exitCodes, [0]);
  assert.equal(app.screen.stops, 1);
  assert.equal(app.transcript.children.length, 0);
}
await checkDisconnect();

async function checkHelpAndFooter(app, autocomplete) {
  app.reply("status", { snapshot: { challenges: state.snapshot.challenges, busy: false } });
  const commands = autocomplete.slashCommandList;
  const before = app.sent.length;
  app.editor.onSubmit("/help");
  const help = app.transcript.children.at(-1);
  const options = ["on", "off", "status", "30m", "1h", "2h", "now"];
  const keepalive = commands.find((command) => command.name === "keepalive");
  assert.equal(keepalive.argumentHint, `[${options.join("|")}]`);
  assert(help.text.includes(`/keepalive ${keepalive.argumentHint}`));
  assert(help.text.includes(keepalive.description));
  assert(help.text.includes("/approval dismiss <id|last>"));
  for (const command of commands) {
    assert(help.text.includes(`/${command.name}${command.argumentHint ? ` ${command.argumentHint}` : ""} `));
  }
  for (const prefix of ["", "1", "2", "ST"]) {
    const line = `/keepalive ${prefix}`;
    const result = await autocomplete.getSuggestions([line], 0, line.length, { force: true });
    assert.deepEqual(Array.from(result.items, (item) => item.value), options.filter((item) => item.startsWith(prefix.toLowerCase())));
  }
  assert.equal(app.sent.length, before);
  for (let width = 20; width <= 120; width++) widthsOk("help notice", help.render(width), width);
  const footer = app.screen.children.at(-1);
  assert.match(footer.render(120)[1], /\x1b\[1;33m待批:2\x1b\[0m/);
  assert.match(app.inputHint.render(120)[0], /\/help/);
  app.reply("status", { snapshot: { challenges: [], busy: false } });
  assert.doesNotMatch(footer.render(120)[1], /待批:/);
}
await checkHelpAndFooter(ui, ui.editor.autocomplete);

async function checkQueuePicker(realComponents) {
  const app = await launch({ realComponents, terminalRows: 24 });
  const enter = realComponents ? "\r" : "enter";
  const down = realComponents ? "\x1b[B" : "down";
  const escape = realComponents ? "\x1b" : "escape";
  const submit = (line) => {
    if (realComponents) {
      app.editor.setText(line);
      app.press(enter);
    } else app.editor.onSubmit(line);
  };
  const items = Array.from({ length: 12 }, (_, i) => ({ id: 40 + i * 2, preview: `job ${i + 1} ${longCjk}` }));
  app.reply("init", { snapshot: { busy: true } });
  app.reply("queue_update", { count: items.length, items });
  const before = app.sent.length;
  submit("/queue");
  assert(app.screen.overlay instanceof app.mod.FramedOverlay);
  assert.equal(app.screen.overlay.list.items.length, items.length);
  assert.equal(app.sent.length, before);
  for (let width = 20; width <= 120; width++) {
    const lines = app.screen.overlay.render(width);
    widthsOk("queue picker", lines, width);
    assert(lines.length <= Math.floor(24 * 0.8), `queue picker height at width ${width}`);
    const footer = lines.slice(lines.findIndex((line) => line.includes("├")) + 1).map(plain).join(" ");
    for (const key of ["Enter", "t 置顶", "e 编辑", "d 删除", "Esc"]) assert(footer.includes(key), key);
    assert.match(plain(lines.at(-1)), /╰.*╯/);
    assert(lines.filter((line) => / \d+\. job /.test(plain(line))).length > 5, `queue rows at width ${width}`);
  }
  app.screen.terminalRows = 16;
  assert(app.screen.overlay.render(20).length <= Math.floor(app.screen.terminalRows * 0.8));
  app.press(escape);
  assert.equal(app.screen.overlay, null);
  assert.equal(app.sent.length, before);

  for (const [key, action] of [
    [enter, { type: "queue_top", steer: true }], ["t", { type: "queue_top", steer: false }],
    ["e", { type: "queue_edit" }], ["d", { type: "queue_drop" }],
  ]) {
    submit("/queue");
    for (let i = 1; i < items.length; i++) app.press(down);
    assert.match(app.screen.overlay.render(20).map(plain).join("\n"), /→ 12\. job/);
    const sentBefore = app.sent.length;
    app.press(key);
    assert.equal(app.screen.overlay, null);
    assert.deepEqual(app.sent.slice(sentBefore), [{ ...action, id: items.at(-1).id }]);
    if (key === "e") {
      app.reply("queue_popped", { id: items.at(-1).id, text: "full draft\n  second line" });
      assert.equal(app.editor.getText(), "full draft\n  second line");
    }
  }

  app.reply("queue_update", { count: 0, items: [] });
  const sentBefore = app.sent.length;
  submit("/queue");
  assert.equal(app.screen.overlay, null);
  assert.equal(app.sent.length, sentBefore);
  assert.match(app.transcript.children.at(-1).text, /排队为空/);
}

async function checkToolDetails(realComponents) {
  const app = await launch({ realComponents });
  const ctrlO = realComponents ? "\x0f" : "ctrl+o";
  const submit = (line) => {
    if (realComponents) {
      app.editor.setText(line);
      app.press("\r");
    } else app.editor.onSubmit(line);
  };
  app.reply("init", { snapshot: { busy: false } });
  const before = app.sent.length;
  submit("/tools last");
  assert.match(app.transcript.children.at(-1).text, /暂无工具调用/);

  const tool = (tool_call_id, status, args = {}, output_preview = `${tool_call_id} details`) => {
    app.reply("tool_call", { tool_call_id, name: tool_call_id, args });
    app.reply("tool_call_update", { tool_call_id, status, output_preview });
    return app.transcript.children.at(-1);
  };
  const old = tool("old", "completed");
  const failed = tool("failed", "failed");
  const error = tool("error", "error");
  const previous = tool("previous", "completed");
  const footer = app.screen.children.at(-1);
  const mode = (width) => footer.render(width).map(plain).join("\n");
  const expanded = (...blocks) => blocks.map((block) => block.render(80).length > 1);

  assert.doesNotMatch(mode(120), /工具详情:/);
  assert.deepEqual(expanded(old, failed, error, previous), [false, false, false, false]);
  assert.equal(app.press(ctrlO)?.consume, true);
  assert.match(mode(20), /工具详情:最近\/失败/);
  assert.deepEqual(expanded(old, failed, error, previous), [false, true, true, true]);

  const args = Object.fromEntries(Array.from({ length: 12 }, (_, i) => [`a${i}`, `arg ${i}`]));
  const output = Array.from({ length: 52 }, (_, i) => `line ${String(i + 1).padStart(3, "0")}`);
  output.push(`tail\t${ESC}[31mplain\u0007`);
  let invalidations = 0;
  const invalidate = previous.invalidate.bind(previous);
  previous.invalidate = () => { invalidations++; invalidate(); };
  const newest = tool("newest", "completed", args, output.join("\r\n"));
  assert.equal(invalidations, 1);
  assert.deepEqual(expanded(old, failed, error, previous, newest), [false, true, true, false, true]);
  app.reply("tool_call_update", { tool_call_id: "previous", status: "failed" });
  assert.deepEqual(expanded(old, failed, error, previous, newest), [false, true, true, true, true]);
  assert.doesNotMatch(newest.render(80).map(plain).join("\n"), /line 052/);

  submit("/tools last");
  const notice = app.transcript.children.at(-1);
  assert(notice instanceof app.mod.NoticeBlock);
  assert.match(notice.text, /^newest\n/);
  const [argsText, outputText] = notice.text.split("参数：\n")[1].split("\n输出：\n");
  assert.deepEqual(JSON.parse(argsText), args);
  assert.equal(outputText, [...output.slice(0, -1), "tail    plain"].join("\n"));
  assert.match(mode(120), /工具详情:最近\/失败/);
  for (let width = 20; width <= 120; width++) {
    const lines = notice.render(width);
    widthsOk("tools last", lines, width);
    assert.match(lines.map(plain).join("\n"), /line 052/);
    widthsOk("tool detail footer", footer.render(width), width);
  }

  app.press(ctrlO);
  assert.match(mode(20), /工具详情:全开/);
  assert.deepEqual(expanded(old, failed, error, previous, newest), [true, true, true, true, true]);
  app.press(ctrlO);
  assert.doesNotMatch(mode(120), /工具详情:/);
  assert.deepEqual(expanded(old, failed, error, previous, newest), [false, false, false, false, false]);
  for (const expected of [/工具详情:最近\/失败/, /工具详情:全开/]) {
    submit("/tools");
    assert.match(mode(120), expected);
  }
  submit("/tools");
  assert.doesNotMatch(mode(120), /工具详情:/);
  for (const [arg, expected] of [["all", "全开"], ["latest", "最近/失败"], ["off", ""]]) {
    submit(`/tools ${arg}`);
    if (expected) assert(mode(120).includes(`工具详情:${expected}`));
    else assert.doesNotMatch(mode(120), /工具详情:/);
  }
  assert.equal(app.sent.length, before);
}

async function checkMidturnSteering(realComponents) {
  const app = await launch({ realComponents });
  const snapshot = { session_id: "s1", busy: true, model: "gemini", auto_approve: { mode: "supervised" } };
  app.reply("init", { snapshot: { ...snapshot, busy: false } });
  app.reply("turn_start", { origin: "principal", text: "检查发布说明" });
  app.reply("tool_call", { role: "coordinator", tool_call_id: "t1", name: "view_file" });
  const tool = app.transcript.children.at(-1);
  app.reply("steer_pending", { count: 2, preview: "请检查第一项" });
  const pending = app.transcript.children.at(-1);
  assert(pending instanceof app.mod.NoticeBlock);
  app.reply("status", { snapshot: { ...snapshot, pending_steers: 2 } });
  const footer = app.screen.children.at(-1);
  const pendingFooter = Array.from({ length: 101 }, (_, index) => footer.render(index + 20));
  app.reply("tool_call_update", { role: "coordinator", tool_call_id: "t1", status: "completed" });
  app.reply("text_chunk", { role: "coordinator", text: "检查前的回复" });
  const before = app.transcript.children.at(-1);
  app.reply("steer_injected", { texts: ["请检查第一项\n  保留缩进", "再查第二项"], count: 2, via: "pre_invocation" });
  const injected = app.transcript.children.at(-1);
  assert(injected instanceof app.mod.NoticeBlock);
  app.reply("status", { snapshot: { ...snapshot, pending_steers: 0 } });
  app.reply("text_chunk", { role: "coordinator", text: "检查后的回复" });
  assert.match(before.text, /检查前/);
  assert.doesNotMatch(before.text, /检查后/);
  assert.equal(app.transcript.children.at(-1).text, "检查后的回复");
  const ordered = app.transcript.children.filter((child) => [tool, pending, before, injected].includes(child));
  assert.deepEqual(ordered, [tool, pending, before, injected]);

  for (let width = 20; width <= 120; width++) {
    const pendingLines = pending.render(width);
    widthsOk("pending steering", pendingLines, width);
    const pendingFlat = pendingLines.map(plain).join("").replace(/\s/g, "");
    assert.match(pendingFlat, /下一轮模型调用前送达.*本轮结束.*下一轮执行.*\/steer--cancel/);
    assert.doesNotMatch(pendingFlat, /工具调用完成/);

    const injectedLines = injected.render(width);
    widthsOk("injected steering", injectedLines, width);
    assert.match(injectedLines.map(plain).join("").replace(/\s/g, ""), /引导已注入.*请检查第一项.*保留缩进.*再查第二项/);

    const withBadge = pendingFooter[width - 20];
    widthsOk("pending steer footer", withBadge, width);
    assert.equal(withBadge.length, 3);
    assert(withBadge[2].includes(`${ESC}[33m引导:2`));
    assert(footer.render(width).every((line) => !line.includes("引导:")));
    if (realComponents) widthsOk("real steering transcript", app.transcript.render(width), width);
  }

  // A session change drops undelivered steering: the principal sees it, with the texts, at every width
  app.reply("steer_dropped", { texts: ["改用方案乙\n  保留缩进", "\u001b[31m别跑全量测试"], count: 2, reason: "session cleared" });
  const dropped = app.transcript.children.at(-1);
  assert(dropped instanceof app.mod.NoticeBlock);
  app.reply("steer_dropped", { count: 1 });
  const droppedBare = app.transcript.children.at(-1);
  assert(droppedBare instanceof app.mod.NoticeBlock);
  assert.notEqual(droppedBare, dropped);
  for (let width = 20; width <= 120; width++) {
    const lines = dropped.render(width);
    widthsOk("dropped steering", lines, width);
    const flat = lines.map(plain).join("").replace(/\s/g, "");
    assert.match(flat, /引导已丢弃.*2条引导未送达已丢弃.*sessioncleared.*重新发送.*改用方案乙.*保留缩进.*别跑全量测试/);
    assert(lines.every((line) => !line.includes(`${ESC}[31m`)), "steering text never carries its own escape codes");
    const bare = droppedBare.render(width);
    widthsOk("dropped steering without texts", bare, width);
    assert.match(bare.map(plain).join("").replace(/\s/g, ""), /引导已丢弃.*1条引导未送达已丢弃.*会话已更换/);
    if (realComponents) widthsOk("real steering transcript", app.transcript.render(width), width);
  }

  // t0221: the host reports dropped steering after session_resumed / session_handoff, whose transcript redraw
  // clears everything before it; the notice that follows the frame stays visible
  for (const [frame, fields, reason, banner] of [
    ["session_resumed", { session_id: "coord-22", title: "旧会话", replayed_messages: [{ role: "user", text: "之前的问题" }] },
      "session switched", /已恢复会话/],
    ["session_handoff", { from_session_id: "coord-23", to_session_id: "coord-24", message_count: 1,
      replayed_messages: [{ role: "user", text: "之前的问题" }] }, "session handed off", /上下文交接/],
  ]) {
    app.reply("steer_pending", { count: 1, preview: "旧提示" });
    const before = app.transcript.children.at(-1);
    app.reply(frame, fields);
    assert(!app.transcript.children.includes(before), `${frame} redraws the transcript`);
    app.reply("steer_dropped", { texts: ["改用方案丙"], count: 1, reason });
    const kept = app.transcript.children.at(-1);
    assert(kept instanceof app.mod.NoticeBlock);
    assert(app.transcript.children.includes(kept));
    for (let width = 20; width <= 120; width++) {
      const lines = kept.render(width);
      widthsOk(`dropped steering after ${frame}`, lines, width);
      const flat = lines.map(plain).join("").replace(/\s/g, "");
      assert.match(flat, /引导已丢弃.*1条引导未送达已丢弃.*重新发送.*改用方案丙/);
      assert(flat.includes(reason.replace(/\s/g, "")));
      const whole = app.transcript.children.flatMap((child) => child.render(width)).map(plain).join("").replace(/\s/g, "");
      assert.match(whole, banner);
      assert(whole.indexOf("引导已丢弃") > whole.search(banner), `${frame}: the notice follows the session banner`);
      if (realComponents) widthsOk("real steering transcript", app.transcript.render(width), width);
    }
  }
}

await checkQueuePicker(false);
await checkToolDetails(false);
await checkMidturnSteering(false);

// ── every string from the host is cleaned where it arrives: no block draws an escape sequence, a control character or
// a text-direction mark; ordinary, Chinese and emoji text (U+200D included) is drawn as sent ──
{
  const app = await launch();
  app.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: [] } });
  // escape sequences (cursor, screen, OSC title and clipboard, DCS, 8-bit CSI), controls and invisible format characters
  const noise = `${ESC}[2J${ESC}[H${ESC}]0;title\u0007${ESC}]52;c;eA==${ESC}\\${ESC}P1$q${ESC}\\\u009b2K${ESC}7\u0008\u000b`;
  const marks = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200b\u200c\u200e\u200f\u2028\u2029\ufeff";
  const dirty = (word) => `${word}${noise}${marks}-end`;
  const HIDDEN = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069\u200b\u200c\u200e\u200f\u2028\u2029\ufeff]/u;
  const LEFTOVER = /\[2J|\[H|\]0;|\]52;|\$q|2K/;
  const drawn = (block) => {
    const text = typeof block.render === "function" ? block.render(80).join("\n") : String(block.text);
    // pi-tui's own styling (SGR) is the only escape left once the drawing's own colours are taken off
    return plain(text);
  };
  const checkClean = (label, block, word) => {
    assert(block, `${label}: a block was drawn`);
    const shown = drawn(block);
    assert(!shown.includes(ESC), `${label}: no escape sequence reaches the drawing: ${JSON.stringify(shown)}`);
    assert(!HIDDEN.test(shown), `${label}: no control or format character is drawn: ${JSON.stringify(shown)}`);
    assert(!LEFTOVER.test(shown), `${label}: an escape sequence is removed whole: ${JSON.stringify(shown)}`);
    assert(shown.includes(`${word}-end`), `${label}: the text itself is drawn: ${JSON.stringify(shown)}`);
  };
  const last = () => app.transcript.children.at(-1);

  app.reply("inbox_received", { text: `[hansa] ${dirty("post")}` });
  assert(last() instanceof app.mod.InboxMessageBlock);
  checkClean("inbox post", last(), "post");
  app.reply("inbox_received", { text: `[hansa] worker report from lane a\n${dirty("report")}` });
  checkClean("worker report", last(), "report");
  app.reply("system_log", { level: "warn", text: dirty("log") });
  checkClean("system_log", last(), "log");
  app.reply("command_result", { text: dirty("result") });
  checkClean("command_result", last(), "result");
  app.reply("approval_challenge", { tool_call_id: dirty("call"), challenge: "uuid-n", tool_name: dirty("tool"), risk: "high" });
  checkClean("approval notice", last(), "tool");
  app.reply("approval_lockdown", { role: "coordinator", session_id: "s1", reason: dirty("lockdown"), challenge_ids: [dirty("id")] });
  checkClean("lockdown notice", last(), "lockdown");
  app.reply("auto_approve_decision", { decision: "deny", tool_name: dirty("denied"), role: "coordinator", reason: "r" });
  checkClean("auto-review notice", last(), "denied");
  app.reply("tool_call", { tool_call_id: "tc-dirty", role: "coordinator", name: dirty("toolname"), args: {} });
  assert(last() instanceof app.mod.ToolCallBlock);
  checkClean("tool name", last(), "toolname");
  assert.equal(last().name, "toolname-end");
  app.reply("text_chunk", { role: "coordinator", text: dirty("words") });
  app.reply("text_chunk", { role: "coordinator", text: ` and ${dirty("more")}` });
  const markdown = last();
  assert.equal(markdown.constructor.name, "Markdown");
  checkClean("coordinator text", markdown, "more");
  assert.equal(markdown.text, "words-end and more-end");
  app.reply("session_resumed", { session_id: "s2", title: dirty("title"),
    replayed_messages: [{ role: "user", text: `[hansa] ${dirty("replayed")}` }, { role: "assistant", text: dirty("answer") }] });
  checkClean("replayed inbox post", app.transcript.children.find((b) => b instanceof app.mod.InboxMessageBlock), "replayed");
  checkClean("replayed coordinator text", last(), "answer");
  checkClean("resume banner", app.transcript.children[0], "title");

  // ordinary text is drawn as sent: Chinese, Markdown, an emoji ZWJ sequence, a subdivision flag, tabs and newlines
  const ordinary = "协调席：**完成** 👩\u200d💻 \u{1F3F4}\u{E0067}\u{E0062}\u{E0065}\u{E006E}\u{E0067}\u{E007F}\n- `a\tb`";
  app.reply("inbox_received", { text: `[hansa] ${ordinary}` });
  assert.equal(last().text, `[hansa] ${ordinary}`);
  app.reply("text_chunk", { role: "coordinator", text: ordinary });
  assert.equal(last().text, ordinary);
  app.reply("system_log", { text: ordinary });
  assert.equal(last().text, ordinary);
  assert.equal(app.mod.cleanHostText(ordinary), ordinary);
  // line endings become newlines; an unterminated OSC loses its introducer, its words stay as text
  assert.equal(app.mod.cleanHostText(`a\r\nb\rc${ESC}]0;open`), "a\nb\nc0;open");
  // the approval confirmation keeps its text: it shows such characters as \uXXXX escapes, never removes them
  const detail = app.mod.cleanHostMessage({ type: "approval_detail", id: `c${ESC}[0m1`, text: "x\u202ey" });
  assert.deepEqual([detail.id, detail.text], ["c1", "x\u202ey"]);
  assert.equal(app.mod.sanitizeApprovalText(detail.text), "x\\u202ey");
  // keys are cleaned too, and a "__proto__" key stays an ordinary property
  const odd = app.mod.cleanHostMessage(JSON.parse('{"type":"x","__proto__":{"polluted":1},"k\\u202e":"v"}'));
  assert.equal(odd.polluted, undefined);
  assert.deepEqual(Object.keys(odd), ["type", "__proto__", "k"]);
}

// ── g6 with pi-tui's own Editor, autocomplete and SelectList, driven by terminal byte sequences ──
let realChecks = "skipped (no pi-tui dist path given)";
if (real) {
  await checkQueuePicker(true);
  await checkToolDetails(true);
  await checkMidturnSteering(true);
  const r = await launch({ realComponents: true });
  const settle = () => new Promise((done) => setTimeout(done, 20));  // autocomplete requests are asynchronous
  const type = (text) => { for (const ch of text) r.press(ch); };
  const paste = (text) => r.press(`\x1b[200~${text}\x1b[201~`);
  const KEY = { enter: "\r", altEnter: "\x1b\r", tab: "\t", newline: "\n", left: "\x1b[D", up: "\x1b[A", down: "\x1b[B",
    shiftTab: "\x1b[Z", esc: "\x1b", ctrlC: "\x03", ctrlG: "\x07", ctrlV: "\x16" };
  const challenges = [
    { tool_call_id: "toolu_01older", challenge: "c1", tool_name: "run_command", risk: "medium", role: "coordinator",
      args: { CommandLine: `python3 -m unittest ${"tests.test_module_with_a_long_name ".repeat(3)}-v` },
      reason: "测试命令需要确认", cwd: "/Users/someone/work/a/really/deep/desk/root/path/repo", created_at: 1 },
    { tool_call_id: "toolu_02newer", challenge: "c2", tool_name: "write_file", risk: "high", role: "helper:operator",
      args: { Path: "/desk/notes.md", Content: "[REDACTED]" }, reason: "需要确认写入目标", cwd: "/desk", created_at: 2 },
  ];
  r.reply("init", { snapshot: { session_id: "s1", busy: false, challenges } });
  await checkHelpAndFooter(r, r.editor.autocompleteProvider);
  r.reply("status", { snapshot: { session_id: "s1", busy: false, challenges } });

  // Tab after a pasted "/approve " offers "last" and the pending IDs; Tab again inserts the selection
  paste("/approve ");
  assert.equal(r.editor.getText(), "/approve ");
  r.press(KEY.tab);
  await settle();
  assert(r.editor.isShowingAutocomplete(), "Tab after a pasted /approve opens its completions");
  r.press(KEY.down);
  r.press(KEY.tab);
  await settle();
  assert.equal(r.editor.getText(), "/approve toolu_01older");
  r.press(KEY.ctrlC);
  paste("/queue cl");
  r.press(KEY.tab);
  await settle();
  assert.equal(r.editor.getText().trimEnd(), "/queue clear");  // the only match is inserted at once
  r.press(KEY.ctrlC);

  // bare /approve: the real SelectList, Down then Enter picks the older challenge
  paste("/approve");
  r.press(KEY.enter);
  await settle();
  if (!r.screen.overlay) { r.press(KEY.enter); await settle(); }  // Enter may first close the command-name menu
  assert(r.screen.overlay, "the /approve picker opened");
  checkApprovePicker(r.screen.overlay, "write_file", "/desk", "需要确认写入目标");
  r.press(KEY.down);
  checkApprovePicker(r.screen.overlay, "python3 -m unittest", "/Users/someone/work/a/really/deep/desk/root/path/repo", "测试命令需要确认");
  r.press(KEY.enter);
  assert.deepEqual(r.sent.at(-1), { type: "approval_detail", id: "c1" });
  r.reply("approval_detail", { id: "c1", ok: true, text: "[approval] toolu_01older · coordinator · medium · run_command" });
  r.screen.overlay.render(120);
  r.press(KEY.enter);  // Enter does not grant here
  assert.deepEqual(r.sent.at(-1), { type: "approval_detail", id: "c1" });
  r.press("y");
  assert.equal(r.screen.overlay, null);
  assert.deepEqual(r.sent.at(-1), { type: "slash", line: "/approve c1" });
  const beforeDismiss = r.sent.length;
  assert.equal(r.press(KEY.ctrlG)?.consume, true);
  assert(r.screen.overlay, "Ctrl+G opens the approval picker");
  r.press(KEY.down);
  r.press("D");
  assert.equal(r.sent.length, beforeDismiss);
  r.press("d");
  assert.equal(r.screen.overlay, null);
  assert.deepEqual(r.sent.slice(beforeDismiss), [{ type: "slash", line: "/approval dismiss c1" }]);

  // a multi-line /steer typed with Ctrl+J newlines reaches the host as written
  type("/steer repair this");
  r.press(KEY.newline);
  type("  preserve indentation");
  r.press(KEY.enter);
  await settle();
  assert.deepEqual(r.sent.at(-1), { type: "steer", text: "repair this\n  preserve indentation" });
  // a pasted /steer with first-line indentation and trailing spaces and newline: sent exactly as pasted
  paste("/steer\n  第一行\n    第二行  \n");
  r.press(KEY.enter);
  await settle();
  assert.deepEqual(r.sent.at(-1), { type: "steer", text: "  第一行\n    第二行  \n" });
  assert.equal(r.editor.getText(), "");
  paste("/steer --cancel\n  立即调整\n");
  r.press(KEY.enter);
  assert.deepEqual(r.sent.at(-1), { type: "steer", text: "  立即调整\n", cancel: true });

  // Busy Enter steers a draft that starts with a path.
  r.reply("status", { snapshot: { session_id: "s1", busy: true, challenges } });
  paste("/tmp/example has the failing log");
  let before = r.sent.length;
  r.press(KEY.enter);
  assert.deepEqual(r.sent.slice(before), [{ type: "steer", text: "/tmp/example has the failing log" }]);
  assert.equal(r.editor.getText(), "");
  paste("/compact");
  before = r.sent.length;
  r.press(KEY.altEnter);
  assert.equal(r.sent.length, before);
  assert.equal(r.editor.getText(), "/compact");
  r.press(KEY.ctrlC);
  const busyDraft = "   guide this turn\n  keep the indentation  \n";
  paste(busyDraft);
  r.press(KEY.enter);
  assert.deepEqual(r.sent.at(-1), { type: "steer", text: busyDraft });
  const explicit = "/queue add\n  another prompt  \n";
  paste(explicit);
  r.press(KEY.enter);
  assert.deepEqual(r.sent.at(-1), { type: "prompt", text: explicit });
  r.press(KEY.shiftTab);
  assert.deepEqual(r.sent.at(-1), { type: "set_busy_submit_mode", mode: "queue" });
  paste("next turn");
  r.press(KEY.enter);
  assert.deepEqual(r.sent.at(-1), { type: "prompt", text: "next turn" });

  // Up from an empty editor pops the queued prompt into the editor.
  r.reply("queue_update", { count: 1, items: [{ id: 7, preview: "check the CI log" }] });
  r.press(KEY.up);
  assert.deepEqual(r.sent.at(-1), { type: "pop_queued" });
  r.reply("queue_update", { count: 0, items: [] });
  r.reply("queue_popped", { id: 7, text: "check the CI log" });
  assert.equal(r.editor.getText(), "check the CI log");
  r.press(KEY.ctrlC);

  // Ctrl+V, then insert_text in the middle of a draft goes where the real cursor is.
  type("compare  with the old one");
  for (let i = 0; i < " with the old one".length; i++) r.press(KEY.left);
  r.press(KEY.ctrlV);
  assert.deepEqual(r.sent.at(-1), { type: "paste_image" });
  r.reply("insert_text", { text: "/desk/.hansa/attachments/pasted-1.png" });
  assert.equal(r.editor.getText(), "compare /desk/.hansa/attachments/pasted-1.png with the old one");
  // the real SelectList in a 120x24 terminal with nine challenges
  const tall = await launch({ realComponents: true, terminalRows: 24 });
  tall.reply("init", { snapshot: { session_id: "s1", busy: false, challenges: manyChallenges } });
  tall.editor.onSubmit("/approve");
  checkPickerFits(tall, 120, 24);
  tall.screen.terminalRows = 18;  // the terminal shrank while the picker was open: the next render fits again
  checkPickerFits(tall, 120, 18);
  tall.screen.terminalRows = 16;
  checkPickerFits(tall, 20, 16);
  await checkDisconnect({ realComponents: true });
  realChecks = "passed";
}

process.stdout.write(`real pi-tui Editor/SelectList checks: ${realChecks}\n`);
process.stdout.write(`ok ${checked} rendered lines within width (${real ? "real pi-tui" : "stand-in"} width helpers)\n`);
