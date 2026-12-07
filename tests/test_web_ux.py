"""The web page's shortcuts: Cost's jump to Settings > Prices, answering a to-do on the page (Desk.answer_ask_from_page,
POST /api/todos/close), the Tasks filters (debounced title, Clear filters, results kept while reloading), and
Settings' stale-server notice with copyable commands (serve_code in GET /api/settings). Offline: the web handler
runs without a socket, the page in node's vm with the shared stand-in DOM (DeskCase.PAGE_HARNESS)."""
import contextlib
import json
import os
import shutil
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tests.git_env as git_env  # noqa: E402,F401 - as hansa is imported: every git in a test reads it

import hansa  # noqa: E402
from hansa import cost, run, views, web  # noqa: E402
from hansa.desk import Desk, public_settings, read_json  # noqa: E402
from tests.kit import setUpModule  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402

PAGE = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"
MARKER = '    } else throw new Error("unknown regression scenario: " + ask);'
STALE = "hansa serve runs 0.9.0 (installed 2026-11-30 09:00), but 1.0.0 was installed 2026-12-06 10:00: restart it"

SCENARIOS = r'''
    } else if (ask === "settings-fix-ux-cost-prices") {
      const zh = process.argv[4] === "zh", flush = () => new Promise(resolve => setImmediate(resolve));
      const jump = () => find(el => el.tag === "button" && el.attrs["data-open-prices"] !== undefined, ids["#tab-cost"]);
      const focused = () => document.activeElement === ids["#fetch-prices"] && ids["#fetch-prices"].scrolled === true;
      // Cold: Settings never rendered, and its reply still on its way when the button is pressed.
      run('S = null; settingsPanels = {}; settingsNavButtons = {}; settingsGroup = "providers"');
      ids["#tab-settings"].replaceChildren(); delete ids["#fetch-prices"];
      await run('show("cost")'); await flush();
      const button = jump();
      check(button, "no jump to Prices in the unpriced warning");
      check(button.textContent === (zh ? "前往设置价目" : "Open Prices settings"), "jump words: " + button.textContent);
      check(button.parentElement.parentElement.className === "cost-warning", "the jump is not inside .cost-warning");
      let releaseSettings;
      settingsGetGate = new Promise(resolve => { releaseSettings = resolve; });
      const opening = button.click(); await flush();
      check(run("current") === "settings" && run("settingsGroup") === "prices" && !ids["#tab-settings"].hidden,
        "the jump did not open Settings on Prices");
      check(document.activeElement !== ids["#fetch-prices"], "focused before Settings was rendered");
      releaseSettings(); await opening; await flush(); settingsGetGate = null;
      check(!run("settingsPanels.prices.hidden") && run("settingsPanels.providers.hidden"), "Prices is not the group shown");
      check(focused(), "fetch button not focused and scrolled to after the first load");
      // Warm: Settings loaded, on another group, the button no longer focused.
      run('showSettingsGroup("providers")'); document.activeElement = null; ids["#fetch-prices"].scrolled = false;
      await run('show("cost")'); await flush();
      await jump().click(); await flush();
      check(run("current") === "settings" && !run("settingsPanels.prices.hidden"), "warm jump did not show Prices");
      check(focused(), "fetch button not focused and scrolled to when Settings was loaded");
      // No unpriced model: no button.
      given["/api/cost"] = {...given["/api/cost"], unpriced_models:[]};
      await run('show("cost")'); await flush();
      check(!jump(), "a jump without unpriced models");
    } else if (ask === "settings-fix-ux-todos") {
      const flush = () => new Promise(resolve => setImmediate(resolve));
      const report = given["/api/todos"], closes = [];
      let closeReply = {status:200, body:{ok:true}};
      const base = ctx.fetch;
      ctx.fetch = async (path, options) => {
        if (options?.method === "POST" && path === "/api/todos/close") {
          const body = JSON.parse(options.body); closes.push(body);
          const reply = JSON.parse(JSON.stringify(closeReply.body));
          if (closeReply.status === 200 && reply.ok) {
            const row = report.rows.find(r => r.id === body.id);
            Object.assign(row, {closed:1700000500, answer:body.answer, closed_by:"page"}); reply.ask = row;
          }
          return {status:closeReply.status, headers:{get:name => name.toLowerCase() === "x-hansa-serve" ? "1" : null},
            json:async () => reply};
        }
        return base(path, options);
      };
      await run('show("todos")'); await flush();
      const root = ids["#tab-todos"], submit = form => form.on.submit({preventDefault() {}});
      const rowOf = id => descendants(root, "tr").find(tr => tr.kids[0]?.textContent === String(id));
      check(!descendants(rowOf(6), "form").length && !descendants(rowOf(6), "input").length, "a closed to-do has an answer box");
      check(rowOf(6).kids[6].textContent === "Done already", "closed outcome missing");
      const form = descendants(rowOf(7), "form")[0], input = descendants(form, "input")[0];
      const button = descendants(form, "button")[0], error = descendants(form, "p")[0];
      check(form && input && button && error, "an open to-do has no answer box");
      check(button.textContent === run("T.todoAnswerClose") && button.type === "submit" && !button.disabled && !input.disabled,
        "answer button missing or disabled");
      check(input.attrs.maxlength === "4000" && input.attrs["aria-label"].includes(run("T.todoAnswer")), "answer box attributes");
      input.value = "   "; await submit(form);
      check(!closes.length && !error.hidden && error.textContent === run("T.todoAnswerEmpty"), "an empty answer was sent");
      input.value = "x".repeat(4001); await submit(form);
      check(!closes.length && error.textContent === run("T.todoAnswerLong(4000)"), "an over-long answer was sent");
      closeReply = {status:400, body:{ok:false, problems:["to-do #7 is already closed; nothing changed"]}};
      input.value = "  Yes, granted  "; await submit(form);
      check(closes.length === 1 && closes[0].id === 7 && closes[0].answer === "Yes, granted", "answer not posted: " + JSON.stringify(closes));
      check(!error.hidden && error.textContent.includes(run("T.todoCloseFailed")) && error.textContent.includes("already closed"),
        "refusal not shown at its row: " + error.textContent);
      check(!button.disabled && !input.disabled && input.value === "  Yes, granted  ", "controls not given back after a refusal");
      closeReply = {status:200, body:{ok:false, code:"outside_local_only", problems:["refused"]}};
      await submit(form);
      check(error.textContent.includes(run("T.outsideLocked")), "outside refusal not explained");
      closeReply = {status:200, body:{ok:true}};
      let release; const gate = new Promise(resolve => { release = resolve; });
      const held = ctx.fetch;
      ctx.fetch = async (path, options) => { if (options?.method === "POST") await gate; return held(path, options); };
      const pending = submit(form); await flush();
      check(button.disabled && input.disabled && button.textContent === run("T.todoClosing"), "controls open while sending");
      await submit(form);  // a second press while sending sends nothing
      release(); await pending; await flush(); ctx.fetch = held;
      check(closes.length === 3, "a press while sending was sent too");
      check(!descendants(root, "form").length && rowOf(7).kids[6].textContent === "Yes, granted" &&
        rowOf(7).kids[5].textContent === run("T.todoDone"), "the list did not reload with the answer");
      // Outside this machine, with the switch off: the boxes are closed, before and after the rule arrives.
      report.rows.unshift({id:8, text:"Another", why:"", holds:false, created:1700000600, closed:null});
      run('readOutsideRule({from_outside:true, settings:{settings_from_outside:false}})');
      await run("loadTodos()"); await flush();
      const locked = descendants(rowOf(8), "button")[0], lockedInput = descendants(rowOf(8), "input")[0];
      check(locked.disabled && lockedInput.disabled && locked.title === run("T.outsideLocked"), "answer open while locked");
      run('readOutsideRule({from_outside:false, settings:{}})');
      check(!locked.disabled && !lockedInput.disabled, "the rule's change did not reopen the answer box");
      lockedInput.value = "Done"; run("SETTINGS_LOCKED = true"); await submit(descendants(rowOf(8), "form")[0]);
      check(closes.length === 3, "sent while locked");
      // Opened before Status or Settings read the rule, To-dos asks for it itself.
      for (const [outside, open] of [[true, false], [false, true]]) {
        given["/api/settings"] = {...given["/api/settings"], from_outside:outside,
          settings:{...given["/api/settings"].settings, settings_from_outside:false}};
        run("outsideRuleLoaded = false; outsideRuleFlight = null; SETTINGS_LOCKED = true");
        const asked = settingsGetCount;
        await run("loadTodos()"); await flush(); await flush();
        const box = descendants(rowOf(8), "input")[0];
        check(settingsGetCount === asked + 1, "To-dos did not read the outside rule");
        check(box.disabled === !open && run("SETTINGS_LOCKED") === outside, "the rule did not set the answer box: " + outside);
      }
    } else if (ask === "settings-fix-ux-tasks") {
      const zh = process.argv[4] === "zh", flush = () => new Promise(resolve => setImmediate(resolve));
      const gets = () => apiGets.filter(p => p.startsWith("/api/tasks?"));
      const query = () => new URLSearchParams(gets().at(-1).split("?")[1]);
      const original = ctx.fetch;
      let release, gate = new Promise(resolve => { release = resolve; });
      ctx.fetch = async (...args) => { const r = await original(...args); if (gate && args[0].startsWith("/api/tasks")) await gate; return r; };
      const first = run('show("tasks")'); await flush();
      const results = run("tasksResults");
      check(results.textContent.includes(run("T.tasksLoading")) && results.attrs["aria-busy"] === "true", "first load says nothing");
      release(); await first; gate = null; await flush();
      check(descendants(results, "table").length === 1 && results.attrs["aria-busy"] === "false", "first page not shown");
      const clear = ids["#tasks-clear"], words = ids["#tasks-words"], form = descendants(ids["#tab-tasks"], "form")[0];
      check(clear && clear.hidden && clear.disabled && clear.type === "button" && clear.parentElement === form,
        "Clear filters shown with no filter");
      check(clear.textContent === (zh ? "清空筛选" : "Clear filters"), "Clear filters words: " + clear.textContent);
      const type = text => { words.value = text; words.on.input({target:words}); };
      const before = gets().length;
      type("re"); await advance(100); type("rep"); await advance(100); type("report");
      check(!clear.hidden && !clear.disabled, "Clear filters hidden while a title is typed");
      await advance(249); await flush();
      check(gets().length === before, "the title filtered before a quarter second's pause");
      await advance(1); await flush();
      check(gets().length === before + 1 && query().get("words") === "report" && query().get("page") === "1",
        "the paused title did not filter once");
      type("report two"); await form.on.submit({preventDefault() {}}); await flush();
      check(gets().length === before + 2 && query().get("words") === "report two", "Enter did not filter at once");
      await advance(1000); await flush();
      check(gets().length === before + 2, "the typed title filtered again after Enter");
      // Reloading keeps the table in place, dimmed and busy, until the reply.
      const table = descendants(results, "table")[0];
      gate = new Promise(resolve => { release = resolve; });
      ids["#tasks-state"].value = "merged";
      const loading = ids["#tasks-state"].on.change(); await flush();
      check(results.attrs["aria-busy"] === "true" && descendants(results, "table")[0] === table, "the table went away while loading");
      check(!results.textContent.includes(run("T.tasksLoading")), "Loading replaced the shown results");
      release(); await loading; gate = null; await flush();
      check(results.attrs["aria-busy"] === "false" && descendants(results, "table").length === 1, "results not back");
      // Clear filters: every filter to its default, page 1, and the button hides again.
      ids["#tasks-lane"].value = "b"; ids["#tasks-days"].value = "7"; run("tasksPage = 3");
      await clear.click(); await flush();
      check(["state", "lane", "words"].every(key => ids["#tasks-" + key].value === "") && ids["#tasks-days"].value === "all",
        "filters not reset");
      const q = query();
      check(q.get("page") === "1" && q.get("state") === "" && q.get("lane") === "" && q.get("words") === "" && q.get("days") === "all",
        "cleared filters not requested: " + q);
      check(clear.hidden && clear.disabled, "Clear filters still shown at the defaults");
      // A slower, older reply never replaces the newer one, nor ends the newer one's busy state.
      const report = given["/api/tasks"], gates = [];
      ctx.fetch = async (...args) => {
        const r = await original(...args);
        if (args[0].startsWith("/api/tasks")) { const g = gates.shift(); if (g) await g.promise; }
        return r;
      };
      const gated = () => { let open; const promise = new Promise(resolve => { open = resolve; }); gates.push({promise}); return open; };
      report.rows = [{id:"t0901", title:"Old reply"}];
      const openOld = gated(); const older = run("loadTasks()"); await flush();
      report.rows = [{id:"t0902", title:"New reply"}];
      const openNew = gated(); const newer = run("loadTasks()"); await flush();
      check(results.attrs["aria-busy"] === "true", "not busy while two loads run");
      openNew(); await newer; await flush();
      check(results.textContent.includes("New reply") && results.attrs["aria-busy"] === "false", "newer reply not shown");
      openOld(); await older; await flush();
      check(results.textContent.includes("New reply") && !results.textContent.includes("Old reply") &&
        results.attrs["aria-busy"] === "false", "the older reply replaced the newer one");
      ctx.fetch = original;
    } else if (ask === "settings-fix-ux-settings") {
      const zh = process.argv[4] === "zh", copies = [];
      ctx.navigator.clipboard = {writeText:async text => { copies.push(text); }};
      await run('show("settings")');
      const tab = ids["#tab-settings"], banner = tab.kids[0];
      check(banner.attrs["data-stale-serve"] !== undefined && banner.attrs.role === "alert", "the stale-server notice is not first");
      check(banner.textContent.includes(run("T.staleServeTitle")) &&
        banner.textContent.includes(zh ? "请重启 hansa serve" : "restart it") && banner.textContent.includes("1.0.0"),
        "the notice does not say what runs: " + banner.textContent);
      const chip = (cmd, root) => find(el => el.className === "cli-chip" && el.attrs["data-cli"] === cmd, root);
      check(chip("hansa up --restart", banner), "no copyable restart command in the notice");
      check(banner.textContent.includes(run("T.staleServeHint")) && !/Ctrl-C|kill/.test(banner.textContent),
        "the notice still asks for a manual stop: " + banner.textContent);
      await descendants(chip("hansa up --restart", banner), "button")[0].click();
      check(copies.at(-1) === "hansa up --restart", "the restart command did not copy: " + copies.at(-1));
      run('showSettingsGroup("lanes")');
      const lanes = run("settingsPanels.lanes"), S = run("S");
      const commands = [`hansa concurrency ${S.concurrency}`, `hansa disk-floor ${S.disk_floor || 0}`];
      check(Object.hasOwn(S, "memory_floor"), "the settings reply has no memory floor to show");
      commands.push(`hansa memory-floor ${S.memory_floor || 0}`);
      for (const cmd of commands) {
        const box = chip(cmd, lanes), button = descendants(box || {kids:[]}, "button")[0];
        check(box && button, "no command chip " + cmd);
        await button.click();
        check(copies.at(-1) === cmd && button.textContent === run("T.copied"), "chip did not copy its own command: " + cmd);
        await advance(1600);
      }
      const concurrency = chip(commands[0], lanes), copy = descendants(concurrency, "button")[0];
      const feedback = find(el => el.attrs.role === "status", concurrency);
      check(copy.textContent === run("T.copy") && copy.attrs["aria-label"].includes(commands[0]), "Copy button words");
      await copy.click();
      check(copies.at(-1) === commands[0] && copy.textContent === run("T.copied") && feedback.textContent === run("T.copied"),
        "copying gave no feedback");
      await advance(1600);
      check(copy.textContent === run("T.copy") && feedback.textContent === "", "Copied did not go back");
      ctx.navigator.clipboard = {writeText:async () => { throw new Error("denied"); }};
      await copy.click();
      check(feedback.textContent === run("T.copyFailed") && copy.textContent === run("T.copy"), "a refused copy said nothing");
      // Read-only outside: the copy buttons stay usable, the rest is disabled.
      run("SETTINGS_LOCKED = true; renderSettings()");
      const lockedLanes = run("settingsPanels.lanes");
      check(descendants(lockedLanes, "button").filter(el => el.className === "cli-chip-copy").every(el => !el.disabled),
        "copy disabled while locked");
      check(descendants(ids["#tab-settings"], "div").some(el => el.attrs["data-outside-notice"] !== undefined), "lock notice missing");
      run("SETTINGS_LOCKED = false");
      run('SERVE_CODE = {serve_code:""}; renderSettings()');
      check(!find(el => el.attrs["data-stale-serve"] !== undefined), "a notice with no stale server");
      // An older reply without the memory floor: no memory-floor field or chip.
      run('delete S.memory_floor; renderSettings(); showSettingsGroup("lanes")');
      check(!find(el => el.className === "cli-chip" && el.attrs["data-cli"].startsWith("hansa memory-floor"), run("settingsPanels.lanes")) &&
        chip(commands[1], run("settingsPanels.lanes")), "memory-floor chip without a memory floor");
'''


@unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
class PageUxTest(DeskCase):
    def page(self, scenario, replies, settings=None):
        harness = self.PAGE_HARNESS
        self.assertEqual(harness.count(MARKER), 1)
        script = self.tmp / "web-ux-page.js"
        script.write_text(harness.replace(MARKER, SCENARIOS + MARKER))
        given = {"/api/settings": settings or public_settings(self.desk), "/api/status": views.status(self.desk),
                 "/api/events": [], **replies}
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(script), str(PAGE), "settings-fix-ux-" + scenario, language],
                                        input=json.dumps(given), capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"ok": True})

    def test_cost_unpriced_warning_jumps_to_prices_and_focuses_fetch_cold_and_warm(self):
        rep = cost.report(self.desk, 7)
        rep.pop("rows", None)
        rep["unpriced_models"] = ["unpriced-engine"]
        self.page("cost-prices", {"/api/cost": rep, "/api/timeline": views.timeline(self.desk)})

    def test_open_todo_is_answered_and_closed_inline_with_errors_at_its_row(self):
        rows = [{"id": 7, "text": "Grant access", "why": "Only you can", "holds": True, "created": 1700000000,
                 "closed": None},
                {"id": 6, "text": "Old", "why": "", "holds": False, "created": 1690000000, "closed": 1690000100,
                 "reason": "Done already", "closed_by": "coordinator"}]
        self.page("todos", {"/api/todos": {"rows": rows, "page": 1, "pages": 1, "total": 2}})

    def test_tasks_title_is_debounced_clear_resets_and_reload_keeps_the_table(self):
        rows = [{"id": f"t{n:04d}", "title": f"Report {n}", "lane": "a", "state": "merged", "created": 1700000000 + n,
                 "finished": 1700000100 + n, "verdict": "holds"} for n in range(1, 4)]
        self.page("tasks", {"/api/tasks": {"rows": rows, "page": 1, "pages": 3, "total": 120,
                                           "states": ["merged", "queued"], "lanes": ["a", "b"]}})

    def test_settings_shows_stale_server_notice_and_copyable_commands(self):
        with unittest.mock.patch.object(run, "serve_code", return_value=STALE):
            code, body, _ = self.web_request("/api/settings", headers={"Authorization": "Bearer " + self.desk.web_token()})
        self.assertEqual(code, 200)
        self.page("settings", {}, settings=body)


class AnswerFromPageTest(DeskCase):
    def test_answer_closes_the_open_to_do_records_it_and_logs_the_event(self):
        n = self.desk.add_ask("Grant access", why="Only you can", holds=True)
        updated = self.desk.answer_ask_from_page(n, "  Granted  ")
        self.assertEqual((updated["id"], updated["answer"], updated["closed_by"], updated["reason"]),
                         (n, "Granted", "page", ""))
        self.assertTrue(updated["closed"])
        saved = next(a for a in read_json(self.desk.asks_path, []) if a["id"] == n)
        self.assertEqual(saved, updated)
        events = [json.loads(line) for line in self.desk.events_path.read_text().splitlines()]
        closed = [e for e in events if e.get("event") == "ask_closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual((closed[0]["id"], closed[0]["by"], closed[0]["coordinator"], closed[0]["answer"]),
                         (n, "page", False, "Granted"))
        self.assertEqual(views.todo_list(self.desk, state="open")["total"], 0)

    def test_answer_is_redacted_of_saved_keys(self):
        n = self.desk.add_ask("Paste it")
        with unittest.mock.patch.object(Desk, "keys", return_value={"lab": "sk-example-secret-value"}):
            updated = self.desk.answer_ask_from_page(n, "it is sk-example-secret-value")
        self.assertEqual(updated["answer"], "it is [key of lab]")
        self.assertNotIn("sk-example-secret-value", self.desk.asks_path.read_text())
        self.assertNotIn("sk-example-secret-value", self.desk.events_path.read_text())

    def test_refusals_change_nothing(self):
        n = self.desk.add_ask("Grant access")
        before = self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()
        for number, answer, words in ((n, "   ", "give an answer"), (n, "x" * 4001, "4000"),
                                      (n + 5, "Yes", "no to-do"), (n, 5, "text")):
            with self.subTest(answer=str(answer)[:10], number=number):
                with self.assertRaises(ValueError) as caught:
                    self.desk.answer_ask_from_page(number, answer)
                self.assertIn(words, str(caught.exception))
                self.assertEqual((self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()), before)
        self.assertEqual(self.desk.answer_ask_from_page(n, "x" * 4000)["answer"], "x" * 4000)
        after = self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()
        with self.assertRaises(ValueError) as caught:
            self.desk.answer_ask_from_page(n, "Again")
        self.assertIn("already closed", str(caught.exception))
        self.assertEqual((self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()), after)

    def test_the_answer_is_read_and_written_under_the_desks_lock(self):
        n = self.desk.add_ask("Grant access")
        held, seen = [], []
        lock = self.desk.lock

        @contextlib.contextmanager
        def watched():
            with lock():
                held.append(True)
                try:
                    yield
                finally:
                    held.pop()
        real_asks = Desk.asks

        def asks(desk):
            seen.append(("read", bool(held)))
            return real_asks(desk)
        import hansa.desk as desk_module
        real_write = desk_module.write_json

        def write(path, data, *a, **kw):
            if Path(path) == self.desk.asks_path:
                seen.append(("write", bool(held)))
            return real_write(path, data, *a, **kw)
        with unittest.mock.patch.object(self.desk, "lock", watched), \
                unittest.mock.patch.object(Desk, "asks", asks), \
                unittest.mock.patch.object(desk_module, "write_json", write):
            self.desk.answer_ask_from_page(n, "Yes")
        self.assertEqual(seen, [("read", True), ("write", True)])

    def test_a_to_do_the_coordinator_closed_is_not_answered(self):
        n = self.desk.add_ask("Grant access")
        self.desk.close_ask_as_coordinator(n, "done in conversation")
        with self.assertRaises(ValueError):
            self.desk.answer_ask_from_page(n, "Yes")
        saved = next(a for a in self.desk.asks() if a["id"] == n)
        self.assertEqual((saved["closed_by"], saved["reason"], saved["answer"]), ("coordinator", "done in conversation", ""))


class TodoCloseRouteTest(DeskCase):
    def post(self, body, headers=None, handler=None):
        auth = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
        data = json.dumps(body).encode()
        if handler:
            return DeskCase.web_handler_request(handler, "/api/todos/close", method="POST",
                                                headers={**auth, **(headers or {})}, data=data)
        return self.web_request("/api/todos/close", method="POST", headers={**auth, **(headers or {})}, data=data)

    def state(self):
        return self.desk.asks_path.read_bytes(), self.desk.events_path.read_bytes()

    def test_the_page_closes_an_open_to_do_with_its_answer(self):
        n = self.desk.add_ask("Grant access")
        code, body, _ = self.post({"id": n, "answer": "Granted"})
        self.assertEqual(code, 200)
        self.assertEqual(body["ok"], True)
        self.assertEqual((body["ask"]["id"], body["ask"]["answer"], body["ask"]["closed_by"]), (n, "Granted", "page"))
        self.assertTrue(self.desk.asks()[0]["closed"])

    def test_bad_requests_are_400_and_change_nothing(self):
        n = self.desk.add_ask("Grant access")
        before = self.state()
        for body, field in (({"id": True, "answer": "Yes"}, "id"), ({"id": str(n), "answer": "Yes"}, "id"),
                            ({"id": 1.0, "answer": "Yes"}, "id"), ({"answer": "Yes"}, "id"),
                            ({"id": n, "answer": 5}, "answer"), ({"id": n}, "answer")):
            with self.subTest(body=body):
                code, reply, _ = self.post(body)
                self.assertEqual(code, 400)
                self.assertEqual((reply["ok"], reply["field"]), (False, field))
                self.assertEqual(self.state(), before)
        for body, words in (({"id": n, "answer": "  "}, "give an answer"), ({"id": n + 1, "answer": "Yes"}, "no to-do"),
                            ({"id": n, "answer": "y" * 4001}, "4000")):
            with self.subTest(body=str(body)[:40]):
                code, reply, _ = self.post(body)
                self.assertEqual(code, 400)
                self.assertFalse(reply["ok"])
                self.assertIn(words, reply["problems"][0])
                self.assertEqual(self.state(), before)
        self.post({"id": n, "answer": "Yes"})
        after = self.state()
        code, reply, _ = self.post({"id": n, "answer": "Again"})
        self.assertEqual(code, 400)
        self.assertIn("already closed", reply["problems"][0])
        self.assertEqual(self.state(), after)

    def test_the_route_keeps_the_pages_guards(self):
        n = self.desk.add_ask("Grant access")
        before = self.state()
        # no key, a wrong key, or no X-Hansa: forbidden
        for headers in ({"Authorization": None}, {"Authorization": "Bearer wrong"}, {"X-Hansa": None}):
            with self.subTest(headers=headers):
                code, _, _ = self.post({"id": n, "answer": "Yes"}, headers)
                self.assertEqual(code, 403)
        # from outside this machine with the switch off: refused, as other changes are
        for headers in self.outside_cases():
            with self.subTest(outside=headers):
                code, reply, _ = self.post({"id": n, "answer": "Yes"}, headers)
                self.assertEqual(code, 200)
                self.assertEqual((reply["ok"], reply["code"]), (False, "outside_local_only"))
        self.assertNotIn("/api/todos/close", web.OUTSIDE_OPEN_POSTS)
        # a page bound beyond this machine only shows
        code, reply, _ = self.post({"id": n, "answer": "Yes"}, handler=DeskCase.web_handler(self.desk, "192.0.2.1"))
        self.assertEqual((code, reply["code"]), (200, "page_read_only"))
        self.assertEqual(self.state(), before)

    def test_from_outside_with_the_switch_on_the_answer_is_taken(self):
        self.assertTrue(self.page_save(lambda s: s.__setitem__("settings_from_outside", True))["ok"])
        n = self.desk.add_ask("Grant access")
        code, reply, _ = self.post({"id": n, "answer": "Yes"}, {"Host": "desk.example"})
        self.assertEqual((code, reply["ok"]), (200, True))


class SettingsServeCodeTest(DeskCase):
    def settings(self):
        code, body, _ = self.web_request("/api/settings", headers={"Authorization": "Bearer " + self.desk.web_token()})
        self.assertEqual(code, 200)
        return body

    def test_settings_reply_has_no_serve_code_when_none_runs(self):
        body = self.settings()
        self.assertEqual(body["serve_code"], "")
        self.assertNotIn("serve_code_message", body)

    def test_settings_reply_says_when_serve_runs_older_code(self):
        state = {"state": "up", "pid": 4242, "quiet": 0, "answers": True}
        with unittest.mock.patch.object(run, "server_state", return_value=state) as server, \
                unittest.mock.patch.object(run, "serve_code", return_value=STALE) as code:
            body = self.settings()
        code.assert_called_once()
        self.assertEqual(code.call_args.args[1], state)
        server.assert_called_once()
        self.assertEqual(body["serve_code"], STALE)
        self.assertEqual(body["serve_code_message"]["code"], "serve_code")
        self.assertEqual(body["serve_code_message"]["values"]["build"], "1.0.0")

    def test_a_running_server_sees_an_upgrade_installed_while_it_runs(self):
        """hansa serve keeps build() and installed() cached from its start (what record_serve_code records); an
        install that replaces BUILD later, with those caches left as they are, still shows in /api/settings."""
        package = self.tmp / "installed" / "hansa"
        package.mkdir(parents=True)
        (package / "BUILD").write_text("oldbuild\n")
        os.utime(package / "BUILD", (1790000000, 1790000000))
        for f in (hansa.build, hansa.installed):
            f.cache_clear()
            self.addCleanup(f.cache_clear)  # later tests get this checkout's own answers again
        with unittest.mock.patch.object(hansa, "__file__", str(package / "__init__.py")), \
                unittest.mock.patch.object(hansa, "_handed", ""):
            loaded = hansa.build(), hansa.installed()  # primed as hansa serve primes them at its start
            self.assertEqual(loaded, (f"{hansa.__version__} oldbuild", 1790000000))
            run.record_serve_code(self.desk)
            self.assertEqual(read_json(self.desk.state_dir / "serve-code", {})["build"], loaded[0])
            state = {"state": "up", "pid": os.getpid(), "quiet": 0, "answers": True}
            with unittest.mock.patch.object(run, "server_state", return_value=state):
                self.assertEqual(self.settings()["serve_code"], "")  # nothing installed since
                (package / "BUILD").write_text("newbuild\n")
                os.utime(package / "BUILD", (1790086400, 1790086400))
                self.assertEqual((hansa.build(), hansa.installed()), loaded)  # the caches still hold the old answers
                body = self.settings()
        self.assertIn("oldbuild", body["serve_code"])
        self.assertIn(f"{hansa.__version__} newbuild", body["serve_code"])
        self.assertTrue(body["serve_code"].endswith("restart it"))
        self.assertEqual(body["serve_code_message"]["code"], "serve_code")
        self.assertEqual(body["serve_code_message"]["values"]["build"], f"{hansa.__version__} newbuild")

    def test_a_stand_in_for_build_or_installed_is_asked_instead_of_the_installed_code(self):
        state = {"state": "up", "pid": 4242}
        from hansa.desk import write_json
        write_json(self.desk.state_dir / "serve-code", {"pid": 4242, "build": "same", "installed": 1700000000})
        for target in (run, hansa):
            with self.subTest(patched=target.__name__), \
                    unittest.mock.patch.object(target, "build", return_value="same"), \
                    unittest.mock.patch.object(target, "installed", return_value=1700000000):
                self.assertEqual(run.serve_code(self.desk, state), "")


class PageCssTest(unittest.TestCase):
    def test_tasks_results_dim_while_busy(self):
        page = PAGE.read_text()
        rule = page[page.index('#tab-tasks [aria-busy="true"]'):]
        self.assertIn("opacity:", rule[:rule.index("}")])
        self.assertIn('class:"tick price-overwrite-tick"', page)  # not a release tick, which tests find by "tick"


if __name__ == "__main__":
    unittest.main()
