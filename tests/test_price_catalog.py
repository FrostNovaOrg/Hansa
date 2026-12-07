"""Offline catalog downloads, lookup rules and the principal's draft-to-Save workflow."""
import gzip
import io
import ssl
import unittest
import urllib.request
from unittest import mock

from tests.kit import setUpModule  # noqa: F401 - standard test environment
from tests.desk_case import DeskCase
from hansa import price_catalog as pc, web


def entry(rate=1, **cache):
    return {"cost": {"input": rate, "output": 2, **cache}}


class CatalogTest(unittest.TestCase):
    def fetch(self, data, encoding="identity"):
        class Response(io.BytesIO):
            headers = {"Content-Encoding": encoding}

            def read(self, size=-1):
                if not 0 < size <= min(65536, pc.MAX_RESPONSE_BYTES + 1):
                    raise AssertionError("unbounded read")
                return super().read(size)

        with mock.patch.object(urllib.request, "build_opener") as build:
            opener = build.return_value
            opener.open.return_value = Response(data)
            result = pc.fetch_catalog()
        request, = opener.open.call_args.args
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 15})
        self.assertEqual(request.full_url, "https://models.dev/api.json")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual({k.lower(): v for k, v in request.header_items()},
                         {"accept": "application/json", "accept-encoding": "gzip", "user-agent": "hansa"})
        https = next(h for h in build.call_args.args if isinstance(h, urllib.request.HTTPSHandler))
        self.assertTrue(https._context.check_hostname)
        self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
        return result

    def test_plain_and_gzip_exact_limit(self):
        data = b'{"ok":1}' + b' ' * 120
        self.assertEqual(pc.MAX_RESPONSE_BYTES, 24 * 1024 * 1024)
        with mock.patch.object(pc, "MAX_RESPONSE_BYTES", len(data)):
            for wire, encoding in ((data, "identity"), (gzip.compress(data), "gzip")):
                self.assertEqual(self.fetch(wire, encoding), {"ok": True, "catalog": {"ok": 1}})

    def test_bad_downloads_are_bounded_and_return_an_error(self):
        with mock.patch.object(pc, "MAX_RESPONSE_BYTES", 128):
            for data, encoding in ((b"{}" + b" " * 127, "identity"), (gzip.compress(b"{}" + b" " * 4096), "gzip"),
                                   (gzip.compress(b"{}") + b"\0" * 128, "gzip"), (gzip.compress(b"{}")[:-3], "gzip"),
                                   (b"{}", "br"), (b'not json', "identity"), (b'[]', "identity"),
                                   *((b'{"x":' + n + b'}', "identity") for n in (b"NaN", b"Infinity", b"-Infinity", b"1e999"))):
                with self.subTest(encoding=encoding, data=data[:30]):
                    reply = self.fetch(data, encoding)
                    self.assertFalse(reply["ok"])
                    self.assertTrue(reply["error"])
        with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=TimeoutError("timed out")):
            self.assertFalse(pc.fetch_catalog()["ok"])

    def test_redirects_use_only_https_without_credentials_and_stop_after_three(self):
        handler = pc._CatalogRedirect()
        handler.parent = mock.Mock()
        request = urllib.request.Request(pc.CATALOG_URL)
        request.timeout = 15

        def redirect(url):
            response = mock.Mock()
            try:
                handler.http_error_307(request, response, 307, "", {"Location": url})
            finally:
                response.close.assert_called_once()
                response.read.assert_not_called()

        for url in ("http://models.dev/catalog", "https://someone@example.org/data", "//@example.org/data", "file:///data"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                redirect(url)
        handler.parent.open.assert_not_called()
        for url in ("/latest", "https://catalog.example/data", "/latest"):
            redirect(url)
        with self.assertRaises(ValueError):
            redirect("/more")
        self.assertEqual(handler.parent.open.call_count, 3)
        self.assertEqual(handler.parent.open.call_args.args[0].full_url, "https://models.dev/latest")

    def test_provider_preference_and_fallback(self):
        names = ("extra", "google", "openai", "anthropic", "openrouter", "deepseek", "xai", "mistral", "alibaba")
        catalog = {name: {"models": {"shared": entry(i)}} for i, name in enumerate(names)}
        for kind, host, expected in (
                ("antigravity", "", "google"), ("subscription", "", "anthropic"), ("codex", "", "openai"),
                ("compatible", "api.anthropic.com", "anthropic"), ("compatible", "API.OpenAI.com", "openai"),
                ("compatible", "generativelanguage.googleapis.com", "google"),
                ("compatible", "openrouter.ai", "openrouter"), ("compatible", "api.deepseek.com", "deepseek"),
                ("compatible", "api.x.ai", "xai"), ("compatible", "api.mistral.ai", "mistral"),
                ("compatible", "dashscope-intl.aliyuncs.com", "alibaba"),
                ("compatible", "openrouter.ai.example.org", "anthropic"), ("", "", "anthropic")):
            with self.subTest(kind=kind, host=host):
                target = {"model": "shared-high" if kind == "antigravity" else "shared",
                          "kind": kind, "base_url": f"https://{host}/v1"}
                self.assertEqual(pc.lookup_prices(catalog, [target])["prices"], {"shared": {"in": names.index(expected), "out": 2}})

    def test_exact_date_version_prefix_and_rate_fields(self):
        catalog = {
            "google": {"models": {"gemini-2.5": entry(0, cache_read=0, cache_write=0.5, cache_write_1h=1),
                                  "gemini-2.5-20261001": entry(3), "dated-2.5-20261001": entry(7)}},
            "anthropic": {"models": {"opus-4-6": entry(1)}},
            "extra": {"models": {"jack": entry(4, cache_read=-1, cache_write=False),
                                 "bad": entry(-1), "huge": entry(10**400),
                                 "nan": entry(float("nan")), "free": entry(0),
                                 "bool": entry(True), "incomplete": {"cost": {"input": 0}}}},
            "openrouter": {"models": {"anthropic/opus-4-6": entry(5)}},
        }
        targets = [
            {"model": "gemini-2-5-high", "kind": "antigravity"}, {"model": "gemini-2.5-20261001"},
            {"model": "gemini-2.5-20261002"}, {"model": "opus-4.6-20261001", "kind": "subscription"},
            {"model": "dated-2-5-20261001", "kind": "antigravity"},
            {"model": "extra/jack"}, {"model": "anthropic/opus-4-6", "kind": "compatible", "base_url": "https://openrouter.ai"},
            *({"model": m} for m in ("jack", "free", "bool", "bad", "nan", "incomplete", "huge", "opus-4.6", "", "--bad", "a b", "jack")),
        ]
        r = pc.lookup_prices(catalog, targets)
        self.assertEqual(r["prices"]["gemini-2-5"], {"in": 0, "out": 2, "cache_read": 0, "cache_write": 0.5, "cache_write_1h": 1})
        self.assertEqual(r["prices"]["gemini-2.5-20261001"]["in"], 3)
        self.assertEqual(r["prices"]["gemini-2.5-20261002"]["in"], 0)
        self.assertEqual(r["prices"]["dated-2-5-20261001"]["in"], 7)
        self.assertEqual(r["prices"]["opus-4.6-20261001"]["in"], 1)
        self.assertEqual(r["prices"]["extra/jack"], {"in": 4, "out": 2})
        self.assertEqual(r["prices"]["anthropic/opus-4-6"]["in"], 5)
        self.assertEqual(r["prices"]["free"]["in"], 0)
        self.assertEqual(r["not_found"], ["bool", "bad", "nan", "incomplete", "huge", "opus-4.6"])

    def test_kindless_effort_names_try_exact_then_base(self):
        catalog = {"google": {"models": {"neon": entry(1), "neon-high": entry(7)}}}
        for kind in ({}, {"kind": ""}):
            with self.subTest(kind=kind):
                targets = [{**kind, "model": model} for model in
                           ("neon-xhigh", "neon-high", "absent-low", "high", "-high", "?", "classifier")]
                result = pc.lookup_prices(catalog, targets)
                self.assertEqual(result["prices"], {"neon": {"in": 1, "out": 2}, "neon-high": {"in": 7, "out": 2}})
                self.assertEqual(result["not_found"], ["absent-low", "high", "classifier"])
        result = pc.lookup_prices(catalog, [{"kind": "antigravity", "model": "neon-high"},
                                            {"kind": "codex", "model": "neon-xhigh"}])
        self.assertEqual(result["prices"], {"neon": {"in": 1, "out": 2}})
        self.assertEqual(result["not_found"], ["neon-xhigh"])

    def test_effort_fallback_counts_each_base_once_and_keeps_first_price(self):
        catalog = {"anthropic": {"models": {"neon": entry(1)}}, "google": {"models": {"neon": entry(5)}}}
        for first, rate in (({"model": "neon", "kind": "antigravity"}, 5), ({"model": "neon-high"}, 1)):
            with self.subTest(first=first), mock.patch.object(pc, "MAX_TARGETS", 2):
                result = pc.lookup_prices(catalog, [first, {"model": "neon-xhigh"}, {"model": "neon"},
                                                    {"model": "unknown-high"}, {"model": "past-limit"}])
                self.assertEqual(result["prices"], {"neon": {"in": rate, "out": 2}})
                self.assertEqual(result["not_found"], ["unknown-high"])

    def test_fallback_targets_cost_history_and_limit(self):
        desk = mock.Mock()
        desk.settings.return_value = {
            "providers": {"owner": {"kind": "compatible", "base_url": "https://api.openai.com", "model": "primary"},
                          "row": {"connection": "owner", "model": "second"}},
            "coordinator": {"provider": "row", "model": "coord"}, "helpers_model": "helper", "prices": {"manual": {}}}
        models = ("primary", "second", "coord", "helper", "manual", "seen", "draft")
        result = {"ok": True, "catalog": {p: {"models": {m: entry(i) for m in models}} for i, p in enumerate(("anthropic", "openai"))}}
        with mock.patch.object(pc, "fetch_catalog", return_value=result), mock.patch.object(pc.cost, "report") as report:
            report.return_value = {"unpriced_models": ["seen", "second"]}
            rates = pc.fetch_desk_prices(desk)["prices"]
            report.assert_called_once_with(desk, days=30)
            self.assertEqual({m: row["in"] for m, row in rates.items()},
                             {"primary": 1, "second": 1, "coord": 1, "helper": 1, "manual": 0, "seen": 0})
            report.return_value = {"unpriced_models": ["seen"]}
            for given, expected in (([], ["seen"]), ([{"model": "draft"}], ["draft", "seen"])):
                self.assertEqual(list(pc.fetch_desk_prices(desk, given)["prices"]), expected)
            report.side_effect = OSError("usage unavailable")
            self.assertEqual(list(pc.fetch_desk_prices(desk, [{"model": "draft"}])["prices"]), ["draft"])
            desk.settings.assert_called_once()
        self.assertEqual(len(pc.lookup_prices({}, ({"model": str(i)} for i in range(205)))["not_found"]), 200)


class PriceCatalogPageTest(DeskCase):
    route = "/api/prices/fetch"

    def test_post_validates_targets_and_respects_access_rules(self):
        self.assertNotIn(self.route, web.OUTSIDE_OPEN_POSTS)
        self.assertEqual(web._desk_forward_timeout("api/prices/fetch?test", post=True), 25)
        with mock.patch.object(pc, "fetch_desk_prices", return_value={"ok": True, "prices": {}, "not_found": []}) as fetch:
            for targets in (None, {}, "abc", [None], [{}], [{"model": 1}], [{"model": "m", "base_url": None}],
                            [{"model": "m", "kind": False}], [{"model": "x"}] * 201):
                with self.subTest(targets=repr(targets)[:40]):
                    self.assertEqual(self.settings_post(self.route, {"targets": targets}, {})[0], 400)
            for headers in ({"X-Hansa": None}, {"Authorization": None}):
                self.assertEqual(self.settings_post(self.route, {}, headers)[0], 403)
            self.assertEqual(self.settings_post(self.route, {}, {"Forwarded": "for=192.0.2.1"})[1]["code"], "outside_local_only")
            auth = {"Authorization": "Bearer " + self.desk.web_token(), "X-Hansa": "1"}
            _, reply, _ = self.web_handler_request(self.web_handler(self.desk, host="0.0.0.0"), self.route,
                                                   method="POST", headers=auth)
            self.assertEqual(reply["code"], "page_read_only")
            fetch.assert_not_called()
            before = self.settings_and_keys()
            for body in ({}, {"targets": []}, {"targets": [{"model": "draft", "kind": "codex"}] * 200}):
                code, reply, _ = self.settings_post(self.route, body, {})
                self.assertEqual(code, 200)
                self.assertTrue(reply["ok"])
                fetch.assert_called_with(self.desk, body.get("targets"))
            self.assertEqual(self.settings_and_keys(), before)
            settings = self.desk.settings()
            settings["settings_from_outside"] = True
            self.assertTrue(self.settings_post("/api/settings", {"settings": settings, "rev": self.desk.settings_rev()}, {})[1]["ok"])
            self.assertTrue(self.settings_post(self.route, {}, {"Host": "desk.example"})[1]["ok"])

    def test_prices_draft_in_both_languages(self):
        marker = '    } else throw new Error("unknown regression scenario: " + ask);'
        scenario = r'''
    } else if (ask === "settings-fix-fetch-prices") {
      const button = () => ids["#fetch-prices"], overwrite = () => ids["#overwrite-prices"];
      const status = () => ids["#price-fetch-status"].textContent, route = "/api/prices/fetch";
      run('showSettingsGroup("prices")');
      check(!overwrite().checked && !apiPosts.length, "fetch must start manually");
      run('S.providers.draft = {connection:"compatible", model:"row"}; S.coordinator.provider = "draft"; S.coordinator.model = "draft-coord"; S.helpers_model = "draft-helper"');
      run('S.prices = {manual:{in:1,out:0}, blank:{in:0,out:0}, cache:{in:0,out:0,cache_read:0}}; renderSettings()');
      const flight = button().click();
      check(button().disabled && overwrite().disabled, "both controls must be disabled during fetch");
      await button().click();
      await flight;
      const [post] = apiPosts;
      check(post.path === route && apiPosts.length === 1, "duplicate fetch or automatic save");
      for (const model of ["row","draft-coord","draft-helper"]) {
        check(post.body.targets.some(t => t.model === model && t.kind === "compatible" && t.base_url === "https://example.org"),
          "missing connection hint for " + model);
      }
      check(post.body.targets.some(t => t.model === "manual"), "missing draft price target");
      check(run("S.prices.row.in === 6 && S.prices.blank.in === 6 && S.prices.manual.in === 1 && S.prices.cache.cache_read === 0"), "wrong merge");
      const summary = run("T.priceFetchSummary(2,2,1)");
      check(status() === summary && run("settingsDirty()"), "missing review summary or dirty state");
      run("renderSettings()"); check(status() === summary, "summary lost on redraw");
      overwrite().checked = true; overwrite().on.change({target:overwrite()});
      await button().click();
      check(run("S.prices.cache.in === 6 && S.prices.manual.in === 6") && settingsPostCount === 0, "overwrite did not stay in draft");
      await run("discardSettings()");
      check(!run('Object.hasOwn(S.prices,"row")') && !status(), "discard kept suggestion or status");
      await button().click(); await run("saveSettings()");
      check(settingsPostCount === 1 && posted.settings.prices.row.in === 6 && !status(), "explicit Save failed");
      overwrite().checked = true; overwrite().on.change({target:overwrite()});
      const editing = button().click();
      run("S.prices.row.in = 17");
      await editing;
      check(run("S.prices.row.in") === 17, "late reply overwrote an edit made during fetch");
      const stale = button().click();
      await run("discardSettings()"); await stale;
      check(run("S.prices.row.in") === 6 && !status(), "late reply repopulated discarded draft");
      given[route] = {ok:false, error:"offline"};
      const before = run("settingText(S.prices)");
      await button().click();
      check(status() === run("T.priceFetchFailed") && before === run("settingText(S.prices)"), "failure changed draft");
      const count = apiPosts.length;
      run("SETTINGS_LOCKED = true; renderSettings()");
      await button().click();
      check(button().disabled && overwrite().disabled && count === apiPosts.length, "locked fetch");
'''
        self.assertEqual(self.PAGE_HARNESS.count(marker), 1)
        prices = {m: {"in": 6, "out": 8} for m in ("manual", "row", "cache", "blank")}
        with mock.patch.object(self, "PAGE_HARNESS", self.PAGE_HARNESS.replace(marker, scenario + marker)):
            self.run_settings_fix_scenario("fetch-prices", {self.route: {"ok": True, "prices": prices, "not_found": ["missing"]}})
