"""The page and the worded messages for a provider of the kind antigravity (Google's agy through hansa's adapter): its
card and form, its refusals in both languages, the rules every adapter kind shares on the page, the page's messages
(hansa/page_messages.py) and the model alert (hansa/alert.py). Each is held beside Codex's, which stays as it was."""
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.git_env as git_env  # noqa: E402 - as hansa is imported: every git in a test reads it
git_env.apply()

from hansa import alert, coord_antigravity, plugin, up, views, web  # noqa: E402
from hansa.desk import public_settings, validate, write_json  # noqa: E402
from tests.kit import setUpModule, as_home  # noqa: E402,F401 - setUpModule: unittest runs it for this module's tests
from tests.desk_case import DeskCase  # noqa: E402

PAGE = Path(__file__).resolve().parent.parent / "hansa" / "ui.html"

# The scenarios below run inside the settings-fix part of DeskCase.PAGE_HARNESS (its find, run, check, change, has,
# visibleText, given, posted and settingsPostReply), before its last "unknown scenario" branch.
SCENARIOS = r'''
    } else if (ask === "settings-fix-antigravity-other-saves") {
      const cases = [
        ['S.coordinator_compact.idle_at = 200000; S.coordinator_compact.working_at = 300000; S.helpers_effort = "low"',
          {session:"antigravity"}, [run("T.savedAntigravityCompact"), run("T.savedHelpersCurrent")]],
        ['S.workers_may_not_read = ["/private/example"]', undefined, [run("T.savedSecurity")]],
      ];
      for (const [edit, reach, present] of cases) {
        // Each save starts from the same draft baseline.
        run('S.coordinator = {provider:"compatible", effort:"max"}; settingsBaseline = settingText(S)');
        run(edit);
        settingsPostReply = {ok:true, coordinator_reach:reach};
        await run("saveSettings()");
        const message = run("settingsSaveState.textContent");
        check(run("settingsFailure") === "", "the save looks failed: " + message);
        check(message === [run("T.saved"), ...present].join(" "), "unexpected save notice: " + message);
      }
      console.log(JSON.stringify({ok:true}));
      return;
    } else if (ask === "settings-fix-antigravity-model-effort") {
      const zh = process.argv[4] === "zh";
      const expected = zh
        ? ["运行中的 Antigravity", "模型和思考强度", "主机解析", "两轮之间", "/model", "/effort", "立即", "切换服务商", "下次启动"]
        : ["running Antigravity", "model and effort", "host resolves", "between turns", "/model", "/effort",
           "immediately", "Switching providers", "next start"];
      const excluded = zh ? ["清空", "默认", "保留", "保持"] : ["clear", "default", "keep", "retain"];
      let fixedNote;
      for (const {settings, draft, reply, providers, notice} of given.coordinator_saves) {
        given["/api/settings"].settings = settings;
        await run("loadSettings()");
        run(`showSettingsGroup(${JSON.stringify(providers ? "providers" : "coordinator")}); Object.assign(S, ${JSON.stringify(draft)})`);
        settingsPostReply = reply;
        await run("saveSettings()");
        const message = run("settingsSaveState.textContent");
        check(run("settingsFailure") === "", "the save looks failed: " + message);
        const prefix = [run("T.saved"), ...(providers ? [run("T.savedProviders")] : [])].join(" ");
        check(message.startsWith(prefix), "missing save confirmation: " + message);
        if (!notice) {
          check(message === prefix, "unrelated coordinator note: " + message);
          continue;
        }
        const note = message.slice(prefix.length).trim();
        check(note === run("T.savedAntigravityModelEffort"), "missing fixed coordinator notice: " + message);
        if (!providers) {
          for (const part of expected)
            check(note.includes(part), "missing " + part + ": " + message);
          for (const part of excluded)
            check(!note.toLowerCase().includes(part), "unexpected " + part + ": " + message);
        }
        fixedNote ??= note;
        check(note === fixedNote, "edits gave different coordinator notices: " + message);
      }
      console.log(JSON.stringify({ok:true}));
      return;
    } else if (ask === "settings-fix-antigravity-input") {
      const path = "/api/antigravity-ui", settings = given["/api/settings"], zh = process.argv[4] === "zh";
      settings.antigravity_ui = {busy_submit_mode:"steer"};
      settings.settings.providers.ag = {kind:"antigravity", model:"gemini-4-neon-high", effort:""};
      settings.settings.coordinator.provider = "compatible";
      await run("loadSettings()"); run('showSettingsGroup("coordinator")');
      const group = () => run("settingsPanels.coordinator");
      const selector = () => ids["#antigravity-busy-submit-mode"];
      const save = () => ids["#save-antigravity-input"];
      const status = () => ids["#antigravity-input-status"];
      const choose = (el, value) => { el.value = value; el.on.change({target:el}); };
      check(!visible(selector(), group()), "the selector is visible for a compatible coordinator");
      const provider = find(el => el.tag === "select" && el.kids.some(o => o.value === "ag"), group());
      choose(provider, "ag");
      check(visible(selector(), group()) && selector().value === "steer", "Antigravity's default selector is missing");
      for (const [mode, words] of [["steer", zh ? "无感注入引导" : "Inject guidance mid-turn"],
                                  ["queue", zh ? "排队等待" : "Queue until turn finishes"]])
        check(selector().kids.some(o => o.value === mode && o.textContent.includes(words)), "missing mode " + mode);
      for (const shortcut of ["/steer mode", "/mode", "Shift+Tab"])
        check(visibleText(shortcut, group()), "missing terminal shortcut " + shortcut);
      choose(selector(), "queue");
      await run("saveSettings()");
      check(!Object.hasOwn(posted.settings, "antigravity_ui") && !Object.hasOwn(posted.settings, "busy_submit_mode"),
        "the mode was sent in the main settings draft");
      check(selector().value === "queue" && !save().disabled && !apiPosts.some(p => p.path === path),
        "the main settings save did not preserve the separate draft");
      given[path] = {ok:false, problems:["cannot parse policy"]};
      await save().click();
      check(status().className === "bad" && status().textContent.includes("cannot parse policy") && !save().disabled,
        "a refused save should explain the error and allow retrying");
      given[path] = {ok:true, busy_submit_mode:"queue"};
      await save().click();
      const last = apiPosts.at(-1);
      check(last.path === path && last.body.busy_submit_mode === "queue", "the separate save sent the wrong request");
      check(save().disabled && status().textContent.includes(zh ? "已保存" : "saved"), "the save did not confirm success");
      const loaded = given["/api/settings"];
      loaded.antigravity_ui = {busy_submit_mode:"queue"}; loaded.from_outside = true;
      for (const wide of [false, true]) {
        loaded.read_only = wide; loaded.settings.settings_from_outside = wide;
        await run("loadSettings()");
        check(visible(selector(), group()) && selector().value === "queue", "the persisted mode was not loaded");
        check(selector().disabled && save().disabled, "a read-only page offers editable terminal input settings");
      }
      console.log(JSON.stringify({ok:true}));
      return;
    } else if (ask === "settings-fix-antigravity-polls") {
      const path = "/api/antigravity-status", root = ids["#tab-status"], zh = process.argv[4] === "zh";
      for (const {status, snapshot, running, nextClaude, editing} of given.polls) {
        given["/api/status"] = status;
        given[path] = snapshot;
        const input = editing ? run('h("input", {value:"unsent reason"})') : null;
        if (input) { root.append(input); input.focus(); }
        const before = apiGets.filter(p => p === path).length;
        await run(`renderStatus(${!editing})`);
        await run("agStatusFlight");
        check(apiGets.filter(p => p === path).length - before === Number(running), "wrong Antigravity poll count");
        const card = find(el => el.id === "status-antigravity", root);
        check(visible(card, root) === running, "wrong Antigravity card visibility");
        if (running) check(card.textContent.includes(snapshot.status.model), "the card lost the live model");
        check(!!find(el => el.tag === "p" && el.textContent.includes("Claude Code") &&
          el.textContent.includes(zh ? "下次启动" : "next start") && visible(el, root), root) === nextClaude,
          "wrong next-start notice");
        if (input) check(document.activeElement === input && input.value === "unsent reason", "polling interrupted editing");
      }
      console.log(JSON.stringify({ok:true}));
      return;
    } else if (ask === "settings-fix-antigravity-autoreview") {
      const reply = given["/api/antigravity-status"];
      const zh = process.argv[4] === "zh";
      const card = status => run(`buildAntigravityCard(${JSON.stringify(status)})`);
      const locked = card(reply);
      for (const part of zh ? ["已锁定", "第 0 层 12", "第 1 层 4", "第 2 层 3", "拒绝 6 次", "协调席及所有助手自", "由 operator 触发"]
                           : ["Lockdown", "Tier 0 12", "Tier 1 4", "Tier 2 3", "6 lockdown denials",
                              "Coordinator and all helpers locked since", "tripped by operator"]) {
        check(locked.textContent.includes(part), "auto-review status missing " + part);
      }
      check(locked.textContent.includes("Repeated safety denials"), "lockdown reason missing");
      check(!find(el => ["button", "input"].includes(el.tag), locked), "the status card offers a control");
      for (const mode of ["autonomous", "tier0_only"]) {
        const snapshot = {...reply.status, auto_approve:{...reply.status.auto_approve, mode, lockdown:{active:false}}};
        const next = card({...reply, status:snapshot});
        check(next.textContent.includes(run(`T.autoReviewModes.${mode}`)), "mode missing: " + mode);
        check(!next.textContent.includes("Repeated safety denials"), "old lockdown reason after mode change");
      }
      check(!card({running:false, status:{}}), "inactive coordinator has a status card");
      console.log(JSON.stringify({ok:true}));
      return;
    } else if (ask.startsWith("settings-fix-antigravity-")) {
      const zh = process.argv[4] === "zh";
      run('showSettingsGroup("providers")');
      const card = name => find(el => el.className === "lane" && el.textContent.startsWith(name), run("settingsPanels.providers"));
      const kindBox = name => find(el => el.tag === "select" && el.kids.some(o => o.value === "subscription"), card(name));
      const choose = (select, value) => { select.value = value; select.on.change({target:select}); };
      const label = name => find(el => el.tag === "label" && el.textContent === run(name), card("compatible"));
      const box = name => { const l = label(name); check(l, "no field " + name); return ids["#" + l.attrs.for]; };
      const said = control => control.attrs["aria-describedby"].split(/\s+/).map(id => ids["#" + id])
        .filter(el => el && !el.hidden).map(el => el.textContent).join(" ");
      const suggestion = given["/api/settings"].antigravity_suggestion;
      check(kindBox("compatible").kids.some(o => o.value === "antigravity" && o.textContent === run("T.antigravity")
        && o.textContent.includes("agy")), "the kind choice does not offer Antigravity by its label");
      choose(kindBox("compatible"), "antigravity");
      const c = card("compatible");
      const command = () => find(el => el.attrs["data-codex-login"] === "", c).textContent;
      if (ask === "settings-fix-antigravity-card") {
        check(box("T.antigravityPath").value === suggestion.antigravity_path && box("T.antigravityHome").value === suggestion.antigravity_home,
          "the two fields are not filled from the suggestion");
        check(label("T.model"), "no model field");
        for (const name of ["T.endpoint", "T.loginDir", "T.codexPath", "T.codexHome", "T.caFile", "T.keyUse", "T.keySeparate"])
          check(!label(name) && !has(run(name), c), "an Antigravity card shows " + name);
        check(!find(el => el.tag === "input" && el.type === "password", c), "an Antigravity card has a key box");
        check(!find(el => el.attrs["data-codex-more"] === "", c), "an Antigravity card shows Codex's folded fields");
        check(run('S.providers.compatible.kind === "antigravity" && !("base_url" in S.providers.compatible) && !("config_dir" in S.providers.compatible)'),
          "the draft keeps another kind's fields");
        check(has(run("T.antigravity"), find(el => el.className === "tag", c)), "the card's tag does not name the kind");
        const help = find(el => el.attrs["data-codex-help"] === "", c);
        for (const part of ["T.antigravityLogin", "T.antigravityMac", "T.antigravityLocalhost", "T.antigravityEffort", "T.antigravityHomeKept"])
          check(visibleText(run(part), help), "the card's help misses " + part);
        for (const part of zh ? ["macOS", "localhost", "回环", "-high", "思考强度", "登录"] : ["macOS only", "localhost", "loopback", "-high", "effort", "sign in"])
          check(help.textContent.includes(part), "the card's help does not say " + part);
        check(command() === `HOME=${suggestion.antigravity_home} ${suggestion.antigravity_path}`, "the sign-in command: " + command());
        change(box("T.antigravityPath"), "/opt/agy tools/agy");
        change(box("T.antigravityHome"), "/opt/ag-home");
        check(command() === "HOME=/opt/ag-home '/opt/agy tools/agy'", "the command does not take the entry's own values: " + command());
        change(label("T.model") && box("T.model"), "gemini-4-neon-high");
        settingsPostReply = {ok:true}; await run("saveSettings()");
        const sent = posted.settings.providers.compatible;
        check(JSON.stringify(Object.keys(sent).sort()) === JSON.stringify(["antigravity_home", "antigravity_path", "effort", "kind", "model"]),
          "Save sent fields Antigravity does not have: " + Object.keys(sent));
        check(sent.antigravity_path === "/opt/agy tools/agy" && sent.antigravity_home === "/opt/ag-home" && sent.model === "gemini-4-neon-high",
          "Save lost the card's values");
        await run("loadSettings()"); run('showSettingsGroup("providers")');
        check(!run("settingsDirty()") && card("compatible").textContent.includes(run("T.antigravity"))
          && find(el => el.attrs["data-codex-login"] === "", card("compatible")).textContent === "HOME=/opt/ag-home '/opt/agy tools/agy'",
          "the saved card does not show its values and command");
        // a second model on the same connection, as for Codex
        const name = find(el => el.attrs["data-new-model-name"] === "", card("compatible")),
          model = find(el => el.attrs["data-new-model-model"] === "", card("compatible"));
        change(name, "ag-fast"); change(model, "gemini-4-neon-low");
        await run("saveSettings()");
        check(JSON.stringify(posted.settings.providers["ag-fast"]) === JSON.stringify({connection:"compatible", model:"gemini-4-neon-low", effort:""}),
          "a second model on the card: " + JSON.stringify(posted.settings.providers["ag-fast"]));
        // the coordinator's choice: Antigravity ACP is now selectable for the coordinator (while Codex remains disabled)
        run('showSettingsGroup("coordinator")');
        const select = find(el => el.tag === "select" && el._settingMeta?.matches("coordinator: provider"), run("settingsPanels.coordinator"));
        for (const value of ["compatible", "ag-fast"]) {
          const option = select.kids.find(o => o.value === value);
          check(option && !option.disabled && option.textContent.includes("Antigravity ACP"), "the coordinator should allow Antigravity ACP for " + value);
        }
        check(!select.kids.find(o => o.value === "other").disabled, "a compatible provider is not offered");
      } else if (ask === "settings-fix-antigravity-switch") {
        change(box("T.antigravityPath"), "/opt/agy"); change(box("T.antigravityHome"), "/opt/ag-home");
        choose(kindBox("compatible"), "codex");
        check(run('S.providers.compatible.kind === "codex" && !("antigravity_path" in S.providers.compatible) && !("antigravity_home" in S.providers.compatible)'),
          "Codex keeps Antigravity's fields");
        choose(kindBox("compatible"), "antigravity");
        check(run('S.providers.compatible.antigravity_path === "/opt/agy" && !("codex_path" in S.providers.compatible) && !("web_search" in S.providers.compatible)'),
          "switching back lost the typed program or kept Codex's fields");
        choose(kindBox("compatible"), "compatible");
        check(run('S.providers.compatible.base_url === "https://example.org" && !("antigravity_path" in S.providers.compatible)'),
          "switching to compatible kept Antigravity's fields");
        choose(kindBox("compatible"), "antigravity");
        settingsPostReply = {ok:true}; await run("saveSettings()");
        check(JSON.stringify(Object.keys(posted.settings.providers.compatible).sort()) === JSON.stringify(["antigravity_home", "antigravity_path", "effort", "kind", "model"]),
          "Save after switching sent: " + Object.keys(posted.settings.providers.compatible));
      } else if (ask === "settings-fix-antigravity-suggestion-refused") {
        check(box("T.antigravityHome").value === "" && box("T.antigravityPath").value === "", "a refused suggestion was filled");
        const home = find(el => el.attrs["data-adapter-home-refused"] === "", c), program = find(el => el.attrs["data-codex-found-refused"] === "", c);
        check(!home.hidden && home.textContent.includes(suggestion.home_problem.values.value) && home.textContent.includes(zh ? "Gemini 目录" : "Gemini folder"),
          "the suggested home's refusal: " + home.textContent);
        check(!program.hidden && program.textContent.includes(suggestion.found), "the found program's refusal: " + program.textContent);
        check(!zh || !/inside or equals|which workers|Gemini folder/.test(home.textContent + program.textContent), "Chinese refusal in English");
        change(box("T.antigravityHome"), "/opt/ag-home");
        check(home.hidden, "the refusal stayed after a folder was typed");
      } else if (ask === "settings-fix-antigravity-problem") {
        change(box("T.antigravityPath"), given.agRefused.antigravity_path);
        change(box("T.antigravityHome"), given.agRefused.antigravity_home);
        settingsPostReply = given.agRefusal; await run("saveSettings()");
        const home = box("T.antigravityHome");
        check(home.attrs["aria-invalid"] === "true", "the refused home is not marked");
        const words = said(home);
        for (const part of [run("T.antigravityHome"), given.agRefused.antigravity_home, given.agGemini, zh ? "Gemini 目录" : "the account's Gemini folder"])
          check(words.includes(part), "the refusal at the home misses " + part + ": " + words);
        check(!zh || !/inside or equals|Gemini folder|keeps its own/.test(words), "the Chinese page shows the server's English: " + words);
        check(box("T.antigravityPath").attrs["aria-invalid"] !== "true", "the refusal marked the program too");
      } else if (ask === "settings-fix-antigravity-rules") {
        // every rule's words, from a detail as the server gives it (desk.py, _AdapterFences)
        for (const detail of given.agDetails) {
          const shown = run(`settingsReplyProblems(${JSON.stringify({problems:[detail.english], problem_details:[detail]})})[0]`);
          check(shown.startsWith("compatible · " + run(detail.values.field === "antigravity_path" ? "T.antigravityPath" : "T.antigravityHome")),
            "the rule is not at its field: " + shown);
          check(shown !== detail.english && (!zh || !/must be|cannot be|overlaps|inside or equals|which workers/.test(shown)),
            "the rule " + detail.values.rule + " is the server's English: " + shown);
          check(shown.includes(detail.values.value ?? "") , "the rule does not name the value: " + shown);
        }
      } else throw new Error("unknown antigravity scenario: " + ask);
    } else if (ask === "settings-fix-adapter-homes") {
      given["/api/settings"].codex_homes_no_read = [{provider:"cx", path:"~/codex-home"}, {provider:"ag", path:"~/antigravity-home"}];
      await run("loadSettings()"); run('showSettingsGroup("security")');
      const part = find(el => el.attrs["data-codex-homes"] === "", run("settingsPanels.security"));
      for (const word of [run("T.builtInCodex"), "Codex", "Antigravity", "~/codex-home", "cx", "~/antigravity-home", "ag"])
        check(has(word, part), "the sign-in folders kept from workers miss " + word);
    } else if (ask === "settings-fix-adapter-key") {
      // a key typed and not saved, then the kind becomes an adapter kind: nothing of it is kept or sent
      const zh = process.argv[4] === "zh";
      for (const kind of ["antigravity", "codex"]) {
        run("KEY_DRAFTS = {}"); await run("loadSettings()"); run('showSettingsGroup("providers")');
        const card = () => find(el => el.className === "lane" && el.textContent.startsWith("compatible"), run("settingsPanels.providers"));
        const key = () => find(el => el.tag === "input" && el.type === "password" && el.attrs["aria-label"].startsWith("compatible ·"), card());
        change(key(), "sk-typed-not-saved-" + kind);
        check(run("KEY_DRAFTS.compatible") === "sk-typed-not-saved-" + kind, "the typed key is not a draft");
        const select = find(el => el.tag === "select" && el.kids.some(o => o.value === "subscription"), card());
        select.value = kind; select.on.change({target:select});
        check(!run("Object.hasOwn(KEY_DRAFTS, 'compatible')"), kind + " keeps the unsaved key in the draft");
        check(!find(el => el.tag === "input" && el.type === "password", card()), "a " + kind + " card has a key box");
        const keys = keyPosts.length, posts = apiPosts.length;
        settingsPostReply = {ok:true}; await run("saveSettings()");
        const sent = apiPosts.slice(posts);
        check(keyPosts.length === keys && !sent.some(p => p.path === "/api/key"), kind + ": a key was posted");
        check(sent.some(p => p.path === "/api/settings") && sent.every(p => !JSON.stringify(p.body).includes("sk-typed-not-saved")),
          kind + ": the save sent the unsaved key: " + JSON.stringify(sent));
        check(posted.settings.providers.compatible.kind === kind, kind + ": the save did not send the kind");
        given["/api/settings"].settings.providers.compatible = {kind:"compatible", model:"example-model", effort:"", base_url:"https://example.org"};
      }
    } else if (ask === "settings-fix-adapter-overlap") {
      // a Codex and an Antigravity provider whose sign-in folders overlap: each refusal at its own folder field
      const zh = process.argv[4] === "zh";
      run('showSettingsGroup("providers")');
      const card = name => find(el => el.className === "lane" && el.textContent.startsWith(name), run("settingsPanels.providers"));
      const box = (name, label) => {
        const l = find(el => el.tag === "label" && el.textContent === run(label), card(name));
        check(l, name + " has no field " + label); return ids["#" + l.attrs.for];
      };
      const said = control => (control.attrs["aria-describedby"] || "").split(/\s+/).map(id => ids["#" + id])
        .filter(el => el && !el.hidden).map(el => el.textContent).join(" ");
      change(box("cx", "T.codexHome"), given.overlap.codex_home);
      change(box("ag", "T.antigravityHome"), given.overlap.antigravity_home);
      settingsPostReply = given.overlap.reply; await run("saveSettings()");
      for (const [name, label, other, otherName] of [["cx", "T.codexHome", "ag", zh ? "Antigravity 主目录" : "Antigravity home"],
                                                     ["ag", "T.antigravityHome", "cx", zh ? "Codex 主目录" : "Codex home"]]) {
        const control = box(name, label), words = said(control);
        check(control.attrs["aria-invalid"] === "true", name + "'s folder is not marked");
        for (const part of [run(label), other, otherName, zh ? "服务商" : "provider", zh ? "登录目录" : "sign-in folders"])
          check(words.includes(part), name + "'s refusal misses " + part + ": " + words);
        check(!zh || !/overlaps|sign-in|another kind|provider /.test(words), "the Chinese page shows the server's English: " + words);
        const named = zh ? `服务商 ${other} 的 ${otherName} ` : `the ${otherName} of provider ${other}:`;
        check(words.includes(named), name + "'s refusal does not name the other provider's folder as " + named + ": " + words);
      }
'''
MARKER = '    } else throw new Error("unknown regression scenario: " + ask);'


class AntigravityPageTest(DeskCase):

    def ag_entry(self, **fields):
        return {"kind": "antigravity", "model": "gemini-4-neon-high", "effort": "",
                "antigravity_path": str(self.tmp / "tools" / "agy"), "antigravity_home": str(self.tmp / "ag home"),
                **fields}

    # -- the page's settings ---------------------------------------------------------------------------------------
    def page_scenario(self, scenario, **extra):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        harness = self.PAGE_HARNESS
        self.assertEqual(harness.count(MARKER), 1)
        script = self.tmp / "antigravity-page.js"
        script.write_text(harness.replace(MARKER, SCENARIOS + MARKER))
        public = public_settings(self.desk)
        public["antigravity_suggestion"] = {"antigravity_path": "/opt/google/bin/agy",
                                            "antigravity_home": "/Users/someone/antigravity-home"}
        for name in ("compatible", "other"):
            public["settings"]["providers"][name] = {"kind": "compatible", "model": "example-model", "effort": "",
                                                     "base_url": "https://example.org"}
            public["keys"][name] = True
        replies = {"/api/settings": public, "/api/status": views.status(self.desk), "/api/events": [], **extra}
        for key in [k for k in extra if k.endswith("_suggestion")]:
            public[key] = replies.pop(key)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                result = subprocess.run(["node", str(script), str(PAGE), "settings-fix-" + scenario, language],
                                        input=json.dumps(replies), capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"ok": True})

    def test_the_form_fills_the_suggestion_and_saves_only_the_kinds_fields_with_its_help_and_command(self):
        self.page_scenario("antigravity-card")

    def test_saves_explain_compaction_helpers_and_read_restrictions_in_both_languages(self):
        self.page_scenario("antigravity-other-saves")

    def test_terminal_input_settings_show_and_save_the_preference_in_both_languages(self):
        self.page_scenario("antigravity-input")

    def test_terminal_input_mode_reads_persisted_settings_and_prefers_fresh_live_status(self):
        headers = {"Authorization": "Bearer " + self.desk.web_token(), "Host": "desk.example"}
        handler = self.web_handler(self.desk)

        def get(path):
            code, body, _ = self.web_handler_request(handler, path, headers=headers)
            self.assertEqual(code, 200)
            return body

        self.assertEqual(get("/api/settings")["antigravity_ui"], {"busy_submit_mode": "steer"})
        self.assertEqual(get("/api/antigravity-status")["busy_submit_mode"], "steer")
        self.assertEqual(coord_antigravity.save_ui_busy_submit_mode(self.desk, "queue"), [])
        policy = get("/api/settings")
        self.assertEqual(policy["antigravity_ui"]["busy_submit_mode"], "queue")
        self.assertNotIn("antigravity_ui", policy["settings"])

        session = self.record_antigravity_start()
        path = self.desk.state_dir / up.COORDINATOR_STATUS
        now = time.time()
        for mode, updated_at, expected, running in (("steer", now, "steer", True),
                ("invalid", now, "queue", True), ([], now, "queue", True), ("steer", now - 180, "queue", False)):
            with self.subTest(mode=mode, running=running):
                write_json(path, {**session, "busy_submit_mode": mode, "updated_at": updated_at})
                reply = get("/api/antigravity-status")
                self.assertEqual((reply["busy_submit_mode"], reply["running"]), (expected, running))
        self.assertEqual(get("/api/settings")["antigravity_ui"]["busy_submit_mode"], "queue")

    def test_terminal_input_save_uses_the_settings_guards(self):
        path = "/api/antigravity-ui"
        body = {"busy_submit_mode": "queue"}
        for headers in ({"Authorization": None}, {"Authorization": "Bearer invalid"},
                        {"X-Hansa": None}, {"X-Hansa": "yes"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.settings_post(path, body, headers)[0], 403)
        for headers in ({"Host": "desk.example"}, {"X-Forwarded-Host": "desk.example"}):
            with self.subTest(headers=headers):
                self.assert_settings_refused_from_outside(*self.settings_post(path, body, headers)[:2])

        write_json(self.desk.settings_path, {**self.desk.settings(), "settings_from_outside": True})
        wide = self.web_handler(self.desk, "0.0.0.0")
        auth = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
        self.assertTrue(self.web_handler_request(wide, "/api/settings", headers=auth)[1]["read_only"])
        code, reply, _ = self.web_handler_request(wide, path, method="POST", headers=auth, data=json.dumps(body).encode())
        self.assertEqual((code, reply["ok"], reply["code"]), (200, False, "page_read_only"))
        self.assertFalse(coord_antigravity.policy_path(self.desk).exists())
        self.assertEqual(self.settings_post(path, body, {"Host": "desk.example"})[:2], (200, {"ok": True, **body}))

    def test_terminal_input_save_validates_mode_and_preserves_policy(self):
        path = "/api/antigravity-ui"
        policy_path = coord_antigravity.policy_path(self.desk)
        override = {"memory": {"enabled": False}, "ui": {"other_preference": True}}
        write_json(policy_path, override)
        before = policy_path.read_bytes()
        for body in ({}, *({"busy_submit_mode": bad} for bad in (None, 1, True, ["queue"], {}, "QUEUE", " queue", "inject"))):
            with self.subTest(body=body):
                code, reply, _ = self.settings_post(path, body, {})
                self.assertEqual((code, reply["code"], reply["field"]), (400, "invalid_value", "busy_submit_mode"))
                self.assertIn("steer or queue", reply["problems"][0])
                self.assertEqual(policy_path.read_bytes(), before)

        settings_before = self.desk.settings_path.read_bytes()
        for mode in ("queue", "steer"):
            with self.subTest(mode=mode):
                body = {"busy_submit_mode": mode}
                self.assertEqual(self.settings_post(path, body, {})[:2], (200, {"ok": True, **body}))
                self.assertEqual(json.loads(policy_path.read_bytes()), {**override, "ui": {**override["ui"], **body}})
                self.assertEqual(self.desk.settings_path.read_bytes(), settings_before)

        for content, fragment in ((b"{bad", "not valid JSON"), (b"[]", "JSON object"), (b'{"ui": []}', "ui must"),
                                  (b'{"x": NaN}', "not valid JSON")):
            with self.subTest(content=content):
                policy_path.write_bytes(content)
                code, reply, _ = self.settings_post(path, {"busy_submit_mode": "queue"}, {})
                self.assertEqual((code, reply["ok"]), (200, False))
                self.assertIn(fragment, reply["problems"][0])
                self.assertEqual(policy_path.read_bytes(), content)

    def record_antigravity_start(self):
        started_at = time.time()
        session = {"pid": os.getpid(), "start": up.proc_start(os.getpid())}
        write_json(self.desk.state_dir / "coordinator.json", {"kind": "antigravity", "at": started_at})
        write_json(self.desk.state_dir / up.COORDINATOR_START, {
            "kind": "coordinator", "coordinator_kind": "antigravity", "session": session,
        })
        plugin.record_start(self.desk, {
            "kind": "antigravity", "start": started_at, "provider": "ag", "model": "gemini-first", "effort": "max",
            "page_provider": "ag", "page_model": "gemini-first", "page_effort": "max",
        })
        return session

    def test_status_reads_only_the_running_coordinators_snapshot(self):
        session = self.record_antigravity_start()
        path = self.desk.state_dir / "antigravity-status.json"
        snapshot = {**session, "model": "gemini-live", "effort": "high"}

        st = plugin.status(self.desk)
        self.assertTrue(st["running"])
        self.assertIsNone(st["live_model"])
        self.assertIsNone(st["live_effort"])
        self.assertIn("ACP host manages inbox", plugin.status_line(st))
        self.assertNotIn("effort", plugin.status_line(st))
        self.assertEqual((st["kind"], st["provider"], st["page_model"]), ("antigravity", "ag", "gemini-first"))

        for content in ("not JSON", "[]", json.dumps({**snapshot, "pid": os.getpid() + 1}),
                        json.dumps({**snapshot, "start": "another-start"})):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                st = plugin.status(self.desk)
                self.assertEqual((st["live_model"], st["live_effort"]), (None, None))
        write_json(path, snapshot)
        st = plugin.status(self.desk)
        self.assertEqual((st["live_model"], st["live_effort"]), ("gemini-live", "high"))
        self.assertIn("(gemini-live, effort high)", plugin.status_line(st))

        write_json(path, {**snapshot, "start": "", "effort": []})
        st = plugin.status(self.desk)
        self.assertEqual((st["live_model"], st["live_effort"]), ("gemini-live", None))
        self.assertIn("(gemini-live)", plugin.status_line(st))
        write_json(path, {**snapshot, "model": {}})
        st = plugin.status(self.desk)
        self.assertEqual((st["live_model"], st["live_effort"]), (None, "high"))
        self.assertIn("(effort high)", plugin.status_line(st))

        with unittest.mock.patch.object(up, "alive", return_value=False):
            st = plugin.status(self.desk)
        self.assertFalse(st["running"])
        self.assertEqual((st["live_model"], st["live_effort"]), (None, None))

    def test_status_reads_the_acp_hosts_thought_level(self):
        session = self.record_antigravity_start()
        write_json(self.desk.state_dir / up.COORDINATOR_STATUS, {
            **session, "model": "gemini-live", "thought_level": "xhigh",
        })
        st = plugin.status(self.desk)
        self.assertEqual((st["live_model"], st["live_effort"]), ("gemini-live", "xhigh"))

    def test_antigravity_model_and_effort_saves_show_the_same_notice_in_both_languages(self):
        saves = []
        settings = self.desk.settings()
        previous_provider = settings["coordinator"]["provider"]
        settings["providers"]["ag"] = self.ag_entry(model="gemini-first", effort="low")
        settings["coordinator"] = {"provider": "ag", "effort": "max"}
        self.assertEqual(self.desk.save_settings(settings), [])
        for coordinator in ({"provider": "ag", "model": "gemini-next", "effort": "max"},
                            {"provider": "ag", "model": "gemini-next", "effort": "high"},
                            {"provider": "ag", "model": "gemini-next", "effort": ""},
                            {"provider": previous_provider}):
            draft = {"coordinator": coordinator}
            reply = web._save_settings(self.desk, {"settings": {**settings, **draft}})
            self.assertTrue(reply["ok"], reply)
            saves.append({"settings": settings, "draft": draft, "reply": reply, "notice": True})
            settings = self.desk.settings()
        self.page_scenario("antigravity-model-effort", coordinator_saves=saves)
        for save in saves:
            self.assertEqual(save["reply"]["coordinator_reach"], {"session": "antigravity"})

    def test_provider_saves_show_the_fixed_notice_for_the_running_antigravity_provider(self):
        saves = []
        settings = self.desk.settings()
        previous_provider = settings["coordinator"]["provider"]
        settings["providers"]["ag"] = self.ag_entry(model="gemini-first", effort="low")
        settings["coordinator"] = {"provider": "ag"}
        self.assertEqual(self.desk.save_settings(settings), [])

        def save_provider(name, notice, **fields):
            before = self.desk.settings()
            draft = {"providers": {**before["providers"], name: {**before["providers"][name], **fields}}}
            reply = web._save_settings(self.desk, {"settings": {**before, **draft}})
            self.assertTrue(reply["ok"], reply)
            saves.append({"settings": before, "draft": draft, "reply": reply, "providers": True, "notice": notice})

        save_provider("ag", False, effort="medium")  # no host running
        session = self.record_antigravity_start()
        save_provider("ag", True, effort="high")
        save_provider("ag", True, model="gemini-next")
        save_provider("ag", False, note="same model and effort")
        save_provider(previous_provider, False, model="claude-next")

        settings = self.desk.settings()
        settings["coordinator"] = {"provider": previous_provider}
        self.assertEqual(self.desk.save_settings(settings), [])
        save_provider("ag", True, effort="low")  # the live host still uses ag
        save_provider(previous_provider, False, effort="high")
        (self.desk.state_dir / "coordinator.json").unlink()
        write_json(self.desk.state_dir / up.COORDINATOR_STATUS, {**session, "updated_at": time.time(), "provider": "ag"})
        save_provider("ag", True, model="gemini-live")
        self.page_scenario("antigravity-model-effort", coordinator_saves=saves)
        for save in saves:
            reach = save["reply"].get("coordinator_reach", {})
            self.assertEqual(reach.get("provider_model_effort_changed", False), save["notice"])
            self.assertFalse({"model", "effort", "model_why", "moved"} & reach.keys(), reach)

    def save_card_coordinator(self, kind):
        def change(settings):
            settings["providers"]["ag"] = self.ag_entry()
            settings["coordinator"]["provider"] = "ag" if kind == "antigravity" else "claude"

        reply = self.page_save(change)
        self.assertTrue(reply["ok"], reply)

    def card_snapshot(self, pid):
        write_json(self.desk.state_dir / up.COORDINATOR_STATUS, {
            "pid": pid, "pid_start": up.proc_start(pid), "updated_at": time.time(), "model": "gemini-live",
        })

    def card_poll(self, running, *, next_claude=False, editing=False):
        headers = {"Authorization": "Bearer " + self.desk.web_token()}
        code, status, _ = self.web_request("/api/status", headers=headers)
        self.assertEqual(code, 200)
        code, snapshot, _ = self.web_request("/api/antigravity-status", headers=headers)
        self.assertEqual(code, 200)
        self.assertIs(snapshot["running"], running)
        self.assertIs(status["antigravity_coordinator"], running)
        return {"status": status, "snapshot": snapshot, "running": running, "nextClaude": next_claude,
                "editing": editing}

    def test_antigravity_card_shows_without_a_notice_when_antigravity_is_saved(self):
        self.save_card_coordinator("antigravity")
        self.card_snapshot(os.getpid())
        self.page_scenario("antigravity-polls", polls=[self.card_poll(True)])

    def test_antigravity_card_keeps_polling_after_saving_claude_for_the_next_start(self):
        self.save_card_coordinator("antigravity")
        self.card_snapshot(os.getpid())
        before = self.card_poll(True)
        self.save_card_coordinator("claude")
        after = self.card_poll(True, next_claude=True)
        self.assertEqual(after["snapshot"], before["snapshot"])
        self.page_scenario("antigravity-polls", polls=[before, after])

    def test_claude_running_with_antigravity_saved_does_not_poll_for_the_card(self):
        self.save_card_coordinator("antigravity")
        pid = os.getpid()
        start = {"kind": "coordinator", "coordinator_kind": "claude",
                 "session": {"pid": pid, "start": up.proc_start(pid)}}
        write_json(self.desk.state_dir / up.COORDINATOR_START, start)
        self.assertEqual(up.still_runs(start), pid)
        self.page_scenario("antigravity-polls", polls=[self.card_poll(False)])

    def test_no_running_coordinator_has_no_antigravity_card_for_either_saved_kind(self):
        polls = []
        for kind in ("claude", "antigravity"):
            self.save_card_coordinator(kind)
            polls.append(self.card_poll(False))
        self.page_scenario("antigravity-polls", polls=polls)

    def test_stopped_antigravity_card_goes_away_at_the_next_poll_for_either_saved_kind(self):
        for kind in ("antigravity", "claude"):
            with self.subTest(saved=kind):
                self.save_card_coordinator(kind)
                with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                      stdin=subprocess.PIPE) as host:
                    self.card_snapshot(host.pid)
                    before = self.card_poll(True, next_claude=kind == "claude")
                    host.communicate(timeout=20)
                self.page_scenario("antigravity-polls", polls=[before, self.card_poll(False, editing=True)])

    def test_read_only_antigravity_card_shows_live_autoreview_status_in_both_languages(self):
        path = self.desk.state_dir / "coordinator-status.json"
        self.assertFalse(views.antigravity_status(self.desk)["running"])
        write_json(path, {"pid": os.getpid(), "updated_at": time.time(), "model": "test-model", "auto_approve": {
            "mode": "lockdown", "tier0_allow": 12, "tier0_deny": 2, "tier1_cache_hit": 4, "tier2_allow": 3,
            "tier2_deny": 5, "lockdown_denials": 6,
            "lockdown": {"active": True, "reason": "Repeated safety denials", "role": "operator", "at": time.time()},
        }})
        reply = views.antigravity_status(self.desk)
        self.assertTrue(reply["running"])
        self.page_scenario("antigravity-autoreview", **{"/api/antigravity-status": reply})

    def test_switching_kinds_sends_none_of_the_other_kinds_fields(self):
        self.page_scenario("antigravity-switch")

    def test_a_refused_suggestion_shows_why_and_fills_nothing(self):
        own = self.tmp / "account"
        (own / ".gemini").mkdir(parents=True)
        from hansa.desk import antigravity_problems
        pv = {"antigravity_path": str(own / ".claude" / "agy"), "antigravity_home": str(own / ".gemini" / "x")}
        with as_home(own):
            problems = {p.detail["values"]["field"]: p.detail for p in antigravity_problems("", pv, self.desk.settings(), self.desk.root)}
        suggestion = {"antigravity_path": "", "antigravity_home": "", "found": pv["antigravity_path"],
                      "problem": problems["antigravity_path"], "home_problem": problems["antigravity_home"]}
        self.page_scenario("antigravity-suggestion-refused", antigravity_suggestion=suggestion)

    def test_a_home_in_the_accounts_gemini_folder_is_refused_at_its_field_in_the_pages_language(self):
        own = self.tmp / "account"
        (own / ".gemini").mkdir(parents=True)
        s = self.desk.settings()
        s["providers"]["compatible"] = self.ag_entry(antigravity_home=str(own / ".gemini" / "agy"))
        with as_home(own):
            problems = [p for p in validate(s, self.desk.root, page=True) if p.startswith("provider compatible:")]
        self.assertEqual([p.detail["values"]["rule"] for p in problems], ["account_gemini"])
        self.page_scenario("antigravity-problem", agRefusal={"ok": False, "problems": problems,
                                                              "problem_details": [p.detail for p in problems]},
                           agRefused=s["providers"]["compatible"], agGemini=str(own / ".gemini"))

    def rule_details(self):
        """A detail of each rule antigravity_problems gives, as a save's reply carries it."""
        own = self.tmp / "account"
        (own / ".gemini").mkdir(parents=True)
        cases = {"path": {"antigravity_path": "relative/agy"}, "account_home": {"antigravity_home": str(own)},
                 "account_gemini": {"antigravity_home": str(own / ".gemini" / "x")},
                 "overlaps": {"antigravity_home": str(self.desk.root / "inner")},
                 "inside_denied": {"antigravity_path": str(self.tmp / "listed" / "agy")},
                 "other_kind_home": {"antigravity_home": str(self.tmp / "cx home")}}
        seen = {}
        with as_home(own):
            for rule, fields in cases.items():
                s = self.desk.settings()
                s["providers"]["compatible"] = self.ag_entry(**fields)
                s["workers_may_not_read"] = [str(self.tmp / "listed")]
                s["providers"]["cx"] = {"kind": "codex", "model": "gpt-x", "effort": "",
                                        "codex_path": str(self.tmp / "tools" / "codex"), "codex_home": str(self.tmp / "cx home")}
                for p in validate(s, self.desk.root):
                    if str(p).startswith("provider compatible:"):
                        self.assertEqual((p.detail["code"], p.detail["values"]["reason"]), ("field_rule", "antigravity"))
                        seen.setdefault(p.detail["values"]["rule"], {**p.detail, "english": str(p)})
        self.assertEqual(set(seen), set(cases))
        return seen

    def test_every_rule_antigravity_problems_gives_is_worded_in_both_languages_from_the_shared_words(self):
        seen = self.rule_details()
        page = PAGE.read_text(encoding="utf-8")
        for kind, rules in (("Antigravity", set(seen)),
                            ("Codex", {"path", "web_search", "features", "account_home", "account_codex", "overlaps", "inside_denied",
                                      "other_kind_home"})):
            tables = re.findall(rf"validation{kind}:\{{(.*?)\}},\n", page, re.DOTALL)
            self.assertEqual(len(tables), 2)  # Chinese and English
            for table in tables:
                self.assertEqual(set(re.findall(r"(?:^|,)\s*(\w+):(?:\(\)|v) =>", table)), rules)
                # the rules the kinds share, and the account's own folder, come from one place with the names given
                for rule in ("path", "account_home", "overlaps", "inside_denied", "other_kind_home"):
                    self.assertRegex(table, rf"{rule}:(?:\(\)|v) => T\.validationAdapter\.{rule}\(")
                self.assertRegex(table, r"account_(?:codex|gemini):v => T\.validationAdapter\.account\(v, ")
        self.page_scenario("antigravity-rules", agDetails=list(seen.values()))

    def test_the_sign_in_folders_kept_from_workers_are_listed_under_one_heading_for_both_kinds(self):
        self.page_scenario("adapter-homes")

    def test_an_unsaved_key_is_dropped_and_not_sent_when_the_kind_becomes_an_adapter_kind(self):
        self.page_scenario("adapter-key")

    def test_overlapping_sign_in_folders_of_two_kinds_are_refused_at_each_field_in_the_pages_language(self):
        s = self.desk.settings()
        s["providers"]["cx"] = {"kind": "codex", "model": "gpt-x", "effort": "", "codex_path": str(self.tmp / "tools" / "codex"),
                                "codex_home": str(self.tmp / "cx home")}
        s["providers"]["ag"] = self.ag_entry()
        self.assertEqual(self.desk.save_settings(s), [])
        one, outer = self.tmp / "one login", self.tmp / "logins"
        for codex_home, ag_home in ((one, one), (outer, outer / "inner")):
            with self.subTest(codex_home=str(codex_home), antigravity_home=str(ag_home)):
                s = copy.deepcopy(self.desk.settings())
                s["providers"]["cx"]["codex_home"], s["providers"]["ag"]["antigravity_home"] = str(codex_home), str(ag_home)
                problems = [p for p in validate(s, self.desk.root, page=True)
                            if p.detail["values"].get("rule") == "other_kind_home"]
                self.assertEqual([(p.detail["values"]["provider"], p.detail["values"]["other_provider"]) for p in problems],
                                 [("cx", "ag"), ("ag", "cx")])
                self.page_scenario("adapter-overlap", overlap={
                    "codex_home": str(codex_home), "antigravity_home": str(ag_home),
                    "reply": {"ok": False, "problems": problems, "problem_details": [p.detail for p in problems]}})

    # -- the page's messages (page_messages.py) ----------------------------------------------------------------------
    def words(self, records, language):
        return self.message_page(samples=records, language=language)["samples"]

    def test_a_lost_sign_in_names_agys_command_and_ping_and_no_key(self):
        from hansa import page_messages as pm, run
        entry = self.ag_entry()
        login = f"HOME={shlex.quote(entry['antigravity_home'])} {shlex.quote(entry['antigravity_path'])}"
        reason = "not logged in (HTTP 401)"
        text = run.provider_login_problem(entry, "ag", reason)
        records = []
        for resting in (True, False):  # an adapter kind's lost sign-in is told after its timed rest too
            state = {"reason": reason, "rest_kind": "login", "cool_until": time.time() + (600 if resting else -600)}
            record = pm.provider(text, state, "ag", entry=entry)
            self.assertEqual((record["code"], record["values"]["reason"]["code"]), ("provider_login", "codex_not_logged_in"))
            self.assertEqual(record["values"]["login"], f"`{login}`")
            records.append(record)
        for language in ("en", "zh"):
            for shown in self.words(records, language):
                with self.subTest(language=language):
                    for part in (login, "hansa ping ag"):
                        self.assertIn(part, shown)
                    self.assertNotIn("密钥" if language == "zh" else "key", shown)
        # Codex's, as it was
        cx = {"kind": "codex", "model": "m", "codex_path": "/opt/codex", "codex_home": "/opt/cx-home"}
        record = pm.provider(run.provider_login_problem(cx, "cx", reason), {"reason": reason, "rest_kind": "login"}, "cx", entry=cx)
        self.assertEqual((record["code"], record["values"]["reason"]["code"], record["values"]["login"]),
                         ("provider_login", "codex_not_logged_in", "`CODEX_HOME=/opt/cx-home /opt/codex login`"))

    def test_what_keeps_it_from_running_here_is_worded_in_both_languages(self):
        from hansa import page_messages as pm, run
        entry = self.ag_entry(antigravity_path=str(self.tmp / "missing" / "agy"))
        adapter = self.tmp / "contrib" / "antigravity" / "bin" / "claude-or-agy"
        adapter.parent.mkdir(parents=True)
        adapter.write_text("#!/bin/sh\n")
        adapter.chmod(0o755)
        texts = {}
        with unittest.mock.patch.object(run.sys, "platform", "linux"):
            texts["antigravity_not_mac"] = run.antigravity_problem(entry)
        with unittest.mock.patch.object(run.sys, "platform", "darwin"):
            with unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_ADAPTER", self.tmp / "nowhere" / "claude-or-agy"):
                texts["adapter"] = run.antigravity_problem(entry)
            with unittest.mock.patch("hansa.run_providers.ANTIGRAVITY_ADAPTER", adapter):
                texts["program"] = run.antigravity_problem(entry)
                entry["antigravity_path"] = str(adapter)
                texts["antigravity_missing"] = run.antigravity_problem(entry)
        codes = {"antigravity_not_mac": "antigravity_not_mac", "adapter": "antigravity_cannot_run",
                 "program": "antigravity_cannot_run", "antigravity_missing": "antigravity_missing"}
        records = [pm.describe(texts[k]) for k in codes]
        self.assertEqual([r["code"] for r in records], list(codes.values()))
        self.assertEqual([r["values"].get("what") for r in records[1:3]], ["adapter", "program"])
        # as the Status row and a check give it
        self.assertEqual(pm.provider(texts["program"], {}, "ag", entry=self.ag_entry())["code"], "antigravity_cannot_run")
        zh = self.words(records, "zh")
        self.assertEqual(self.words(records, "en"), [texts[k] for k in codes])
        for shown, words in zip(zh, (["macOS", "不是 Mac"], ["Antigravity 适配器", "无法运行", "不存在"],
                                     ["Antigravity 程序", "无法运行"], ["Antigravity 适配器", "缺少"])):
            for word in words:
                self.assertIn(word, shown)
            self.assertNotRegex(shown, r"cannot be run|missing or not|tried on|is missing")
        # Codex's installation problems stay as they were: the server's sentence
        self.assertEqual(pm.describe("Codex program cannot be run: /x (missing or not an executable file)")["code"], "unknown")

    def test_an_unknown_model_is_changed_in_settings_with_no_key_on_page_and_status(self):
        from hansa import page_messages as pm, run
        text = run.model_text("gemini-x", kind="antigravity")
        state = {"model_since": time.time(), "model_unknown": "gemini-x"}
        rest = pm.provider(text, state, "ag", kind="antigravity")
        self.assertEqual((rest["code"], rest["values"]), ("provider_model", {"model": "gemini-x", "kind": "antigravity",
                                                                             "codex": False, "key": False}))
        self.assertEqual(pm.model_values("gemini-x", "antigravity")["kind"], "antigravity")
        self.assertEqual(pm.describe(text, kind="antigravity")["values"]["kind"], "antigravity")
        # a Status row's check, annotated knowing the row's kind
        check = pm.annotate({"ok": False, "detail": text}, ("detail",), codex=True, kind="antigravity")
        self.assertEqual(check["detail_message"]["values"]["kind"], "antigravity")
        for language in ("en", "zh"):
            for shown in self.words([rest, check["detail_message"]], language):
                with self.subTest(language=language):
                    self.assertIn("its model in settings" if language == "en" else "在设置中更改模型", shown)
                    self.assertNotIn("key" if language == "en" else "密钥", shown)
        # Codex's, and the others', as they were
        self.assertEqual(pm.describe(run.model_text("m", kind="codex"))["values"],
                         {"model": "m", "kind": "codex", "codex": True, "key": False})
        self.assertEqual(pm.provider(run.model_text("m", kind="codex"), state | {"model_unknown": "m"}, "cx", kind="codex")["values"],
                         {"model": "m", "kind": "codex", "codex": True, "key": False})
        for kind in ("subscription", "compatible"):
            self.assertEqual(pm.describe(run.model_text("m", kind=kind), kind=kind)["values"]["kind"], kind)

    def test_the_waiting_reason_for_an_unknown_model_names_no_key(self):
        if not shutil.which("node"):
            self.skipTest("needs node to run the page's script")
        script = self.tmp / "waiting.js"
        script.write_text(self.PAGE_HARNESS.replace(MARKER, r'''
    } else if (ask === "settings-fix-model-words") {
      console.log(JSON.stringify(["antigravity", "codex", "compatible"].map(kind => run(`modelChangeZh(${JSON.stringify(kind)})`))));
      return;
''' + MARKER))
        replies = {"/api/settings": public_settings(self.desk), "/api/status": views.status(self.desk), "/api/events": []}
        result = subprocess.run(["node", str(script), str(PAGE), "settings-fix-model-words", "zh"],
                                input=json.dumps(replies), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["在设置中更改模型", "在设置中更改模型", "在网页的“设置 → 服务商”中更改模型或密钥"])
        # the English line: an adapter kind's model is changed in settings, with no key; a compatible endpoint's as before
        script.write_text(self.PAGE_HARNESS.replace(MARKER, r'''
    } else if (ask === "settings-fix-model-words") {
      console.log(JSON.stringify(["antigravity", "codex", "compatible"].map(kind => run(`T.waitReasons.model({model:"gemini-x", kind:${JSON.stringify(kind)}})`))));
      return;
''' + MARKER))
        result = subprocess.run(["node", str(script), str(PAGE), "settings-fix-model-words", "en"],
                                input=json.dumps(replies), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        ag, codex, compatible = json.loads(result.stdout)
        for shown in (ag, codex):
            self.assertIn("does not know model gemini-x", shown)
            self.assertIn("changes its model in settings", shown)
            self.assertNotIn("key", shown)
        self.assertEqual(ag, codex)
        self.assertIn("its model or key on the page", compatible)

    # -- the alert (alert.py) --------------------------------------------------------------------------------------
    def test_the_model_alert_says_to_change_its_model_with_no_key_in_both_languages(self):
        self.alert_fake()
        s = self.desk.settings()
        s["providers"]["ag"] = self.ag_entry()
        s["providers"]["cx"] = {"kind": "codex", "model": "gpt-x", "effort": "", "codex_path": str(self.tmp / "tools" / "codex"),
                                "codex_home": str(self.tmp / "cx home")}
        self.assertEqual(self.desk.save_settings(s), [])
        sent = {}
        for name in ("ag", "cx"):
            self.desk.event("provider_model", provider=name, since=time.time(), model="gemini-x")
            [entry] = [x for x in json.loads(alert.queue_file(self.desk).read_text()) if x["kind"] == "model"
                       and f" {name}" in x["translations"]["en"]]
            sent[name] = entry["translations"]
        for name, words in sent.items():
            with self.subTest(provider=name):
                self.assertIn("next: change its model in settings", words["en"])
                self.assertIn("下一步：在设置中更改它的模型", words["zh"])
                self.assertNotIn("key", words["en"])
                self.assertNotIn("密钥", words["zh"])
        self.assertEqual(sent["ag"]["zh"].replace(" ag：", " cx："), sent["cx"]["zh"])


class PiTuiResumeTest(unittest.TestCase):
    def test_resume_picker_and_replayed_transcript(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("needs node to run the pi-tui frontend")
        script = Path(__file__).with_name("pi_tui_resume.mjs")
        entry = PAGE.parent / "acp_host" / "pi_tui" / "main.mjs"
        result = subprocess.run([node, "--experimental-vm-modules", str(script), str(entry)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_narrow_widths_tool_keys_busy_sync_and_handler_errors(self):
        """A14: no frontend component renders a line wider than its width (20 columns included); A06: session
        scoped tool blocks, empty model/effort lists, busy cleared by the host's idle snapshot, handler errors
        shown. Uses the installed pi-tui when available and requires its real Editor and SelectList checks
        with HANSA_TESTS_NEED_PI_TUI=1."""
        need = "HANSA_TESTS_NEED_PI_TUI"
        require_real = os.environ.get(need) == "1"
        base = PAGE.parent / "acp_host" / "pi_tui"
        real = base / "node_modules" / "@earendil-works" / "pi-tui" / "dist" / "index.js"
        installed = real.is_file()
        if require_real and not installed:
            self.fail(f"{need}=1 requires @earendil-works/pi-tui. "
                      "From the repository root, run: cd hansa/acp_host/pi_tui && npm ci --ignore-scripts")
        node = shutil.which("node")
        if not node:
            if require_real:
                self.fail(f"{need}=1 requires Node to run the real pi-tui checks")
            self.skipTest("needs node to run the pi-tui frontend")
        script = Path(__file__).with_name("pi_tui_render.mjs")
        args = [node, "--experimental-vm-modules", str(script), str(base / "main.mjs")]
        if installed:
            args.append(str(real))
        result = subprocess.run(args, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rendered lines within width", result.stdout)
        if require_real:
            self.assertIn("real pi-tui Editor/SelectList checks: passed", result.stdout.splitlines(),
                          f"{need}=1 requires the real pi-tui checks to pass")


if __name__ == "__main__":
    unittest.main()
