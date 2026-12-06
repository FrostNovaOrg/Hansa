import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(process.argv[2], "utf8");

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
  // Run the real entry point with an in-memory socket and fake terminal components.
  const sent = [];
  const auth = [];
  const unlinked = [];
  const socket = Object.assign(new EventEmitter(), {
    setEncoding() {},
    write(line) {
      const frame = JSON.parse(line);
      (frame.type === "auth" ? auth : sent).push(frame);
    },
  });
  let screen;
  const imports = {
    "node:fs": { default: { readFileSync: () => "launch-token\n", unlinkSync: (path) => unlinked.push(path) } },
    "node:net": { default: { createConnection: () => socket } },
    "node:process": {
      default: { argv: ["node", "main.mjs", "--socket", "fake", "--token-file", "fake.tok"], cwd: () => "/desk", on() {} },
    },
    "@earendil-works/pi-tui": {
      Container, Markdown, Text, Spacer: class {}, ProcessTerminal: class {},
      CombinedAutocompleteProvider: class { constructor(commands) { this.commands = commands; } },
      Editor: class {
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
        requestRender() {}
        addInputListener() {}
        start() {}
        showOverlay(overlay) {
          this.overlay = overlay;
          return { hide: () => { this.overlay = null; } };
        }
      },
      matchesKey: () => false,
      truncateToWidth: (text, width) => text.slice(0, width),
      visibleWidth: (text) => text.length,
      wrapTextWithAnsi: (text) => [text],
    },
  };
  const context = vm.createContext({ setInterval: () => 1, clearInterval() {} });
  const entry = new vm.SourceTextModule(source, { context });
  await entry.link((specifier) => {
    const exports = imports[specifier];
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value);
    }, { context });
  });
  await entry.evaluate();
  // the editor is the focused component; the pending-queue panel sits between the activity line and it
  const [, transcript, , activity, queuePanel] = screen.children;
  const editor = screen.focus;
  return {
    screen, sent, auth, unlinked, editor, transcript, activity,
    submit: (line) => editor.onSubmit(line),
    reply: (type, fields) => socket.emit("data", JSON.stringify({ type, ...fields }) + "\n"),
    transcriptText: () => transcript.children.map((block) => block.text || "").join("\n"),
  };
}

const ui = await launch();
// the first frame authenticates with the token file's content, and the file is unlinked once read
assert.deepEqual(ui.auth, [{ type: "auth", token: "launch-token" }]);
assert.deepEqual(ui.unlinked, ["fake.tok"]);
assert(ui.editor.autocomplete.commands.some((command) => command.name === "resume"));
ui.submit("/resume");
assert.match(ui.transcriptText(), /连接中/);
assert.deepEqual(ui.sent, []);
ui.reply("init", { replayed_messages: [] });
assert(!ui.transcript.children.some((block) => block.badge?.includes("已恢复会话")));
ui.submit("/help");
assert.match(ui.transcriptText(), /\/resume \[id\|last\]/);

ui.submit("/resume");
ui.submit("/resume");
assert.deepEqual(ui.sent, [{ type: "list_sessions" }]);
assert.match(ui.activity.children[0].text, /获取历史会话/);
ui.reply("sessions_list", { sessions: [] });
assert.equal(ui.activity.children.length, 0);
assert(!ui.screen.overlay);
assert.match(ui.transcriptText(), /暂无可恢复/);

const current = "11111111-aaaa-bbbb-cccc-111111111111";
const older = "22222222-aaaa-bbbb-cccc-222222222222";
const sessions = [
  { session_id: current, title: "Current release", current: true, updated_at: "2026-06-01T12:00:00Z", model: "gemini-4-neon" },
  { session_id: older, at: 1736942400, model: "gemini-4-hydrogen" },
];
const openPicker = () => {
  ui.submit("/resume");
  assert.deepEqual(ui.sent.at(-1), { type: "list_sessions" });
  ui.reply("sessions_list", { sessions });
  return ui.screen.overlay.list;
};
ui.reply("turn_start", {});
ui.reply("thought_chunk", { role: "coordinator", text: "Checking release" });
let list = openPicker();
assert.equal(ui.activity.children.length, 1);
assert.match(ui.activity.children[0].text, /Checking release/);
assert.match(list.items[0].label, /Current release ✓ 当前/);
assert.match(list.items[0].description, /2026.*gemini-4-neon.*11111111/);
assert.equal(list.items[1].label, "22222222");
assert.match(list.items[1].description, /2025.*gemini-4-hydrogen.*22222222/);
const beforeCancel = ui.sent.length;
list.onCancel();
assert.equal(ui.screen.overlay, null);
assert.equal(ui.screen.focus, ui.editor);
assert.equal(ui.sent.length, beforeCancel);

ui.submit("/resume");
ui.reply("turn_end", {});
assert.match(ui.activity.children[0].text, /获取历史会话/);
ui.reply("sessions_list", { sessions });
list = ui.screen.overlay.list;
const beforeCurrent = ui.sent.length;
list.onSelect(list.items[list.selectedIndex]);
assert.equal(ui.screen.overlay, null);
assert.equal(ui.sent.length, beforeCurrent);
assert.match(ui.transcriptText(), /已在当前会话中/);

const messages = Array.from({ length: 14 }, (_, i) => ({ role: "user", text: `History message ${i}` }));
messages[12] = { role: "user", text: "[hansa] An inbox notification" };
messages[13] = { role: "assistant", text: "**Earlier answer**" };
const assertReplay = (app) => {
  const blocks = app.transcript.children;
  const banner = blocks.find((block) => block.badge?.includes("已恢复会话"));
  assert.match(banner.text, /22222222.*Earlier release/);
  assert.match(banner.text, /共 14 条.*省略.*2 条/);
  const replayed = blocks.slice(blocks.indexOf(banner) + 1).filter((block) => block.text);
  assert.deepEqual(replayed.map((block) => block.text), messages.slice(-12).map((msg) => msg.text));
  assert.equal(replayed[0].constructor.name, "UserMessageBlock");
  assert.equal(replayed.at(-2).constructor.name, "InboxMessageBlock");
  assert(replayed.at(-1) instanceof Markdown);
};

ui.submit("/resume last");
assert.deepEqual(ui.sent.at(-1), { type: "slash", line: "/resume last" });
ui.reply("tool_call", { tool_call_id: "previous-tool", name: "Old tool" });
ui.reply("text_chunk", { role: "coordinator", text: "Old live output" });
list = openPicker();
list.onSelect(list.items[1]);
assert.equal(ui.screen.overlay, null);
assert.deepEqual(ui.sent.at(-1), { type: "slash", line: `/resume ${older}` });
ui.reply("session_resumed", { session_id: older, title: "Earlier release", replayed_messages: messages });
assertReplay(ui);
assert.equal(ui.transcript.children[0].constructor.name, "NoticeBlock");
assert(!ui.transcript.children.some((block) => block.toolCallId === "previous-tool"));
ui.reply("text_chunk", { role: "coordinator", text: "New live output" });
assert.equal(ui.transcript.children.at(-1).text, "New live output");

const startup = await launch();
startup.reply("system_log", { text: "Startup notice" });
startup.reply("init", { snapshot: { session_id: older }, title: "Earlier release", replayed_messages: messages });
assertReplay(startup);
assert.match(startup.transcript.children[0].text, /Startup notice/);
startup.reply("session_resumed", { session_id: current, replayed_messages: [] });
assert.equal(startup.transcript.children.length, 1);
assert.match(startup.transcriptText(), /11111111/);
