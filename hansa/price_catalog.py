"""Manual, keyless lookup of USD rates per million tokens from models.dev."""
from __future__ import annotations

import gzip
import http.client
import io
import json
import math
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib

from . import cost
from .coord_antigravity import split_antigravity_model_spec
from .desk import Desk, model_name_ok, provider_entry

CATALOG_URL = "https://models.dev/api.json"
FETCH_TIMEOUT_SEC = 15
MAX_RESPONSE_BYTES = 24 * 1024 * 1024
MAX_TARGETS = 200

_PROVIDER_KINDS = {"subscription": "anthropic", "codex": "openai", "antigravity": "google"}
_PROVIDER_DOMAINS = {
    "anthropic.com": "anthropic", "openai.com": "openai", "googleapis.com": "google", "ai.google.dev": "google",
    "openrouter.ai": "openrouter", "deepseek.com": "deepseek", "x.ai": "xai",
    "mistral.ai": "mistral", "aliyuncs.com": "alibaba", "alibabacloud.com": "alibaba",
}


class _CatalogRedirect(urllib.request.HTTPRedirectHandler):
    """A fresh handler per GET. Close redirect bodies without urllib's unbounded drain."""

    def __init__(self):
        self.redirects = 0

    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        url = urllib.parse.urljoin(req.full_url, headers.get("Location", ""))
        parts = urllib.parse.urlsplit(url)
        if (not headers.get("Location") or parts.scheme != "https" or not parts.hostname
                or parts.username is not None or self.redirects >= 3):
            raise ValueError("catalog redirect refused")
        self.redirects += 1
        return self.parent.open(self.redirect_request(req, fp, code, msg, headers, url), timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _bounded_read(stream):
    data = bytearray()
    while chunk := stream.read(min(65536, MAX_RESPONSE_BYTES + 1 - len(data))):
        data.extend(chunk)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("catalog exceeds the size limit")
    return data


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("catalog contains a non-finite number")
    return value


def fetch_catalog() -> dict:
    """Download and validate the catalog, returning {ok, catalog} or {ok, error}."""
    try:
        opener = urllib.request.build_opener(_CatalogRedirect(), urllib.request.HTTPSHandler(
            context=ssl.create_default_context()))
        request = urllib.request.Request(CATALOG_URL, headers={
            "Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "hansa"})
        with opener.open(request, timeout=FETCH_TIMEOUT_SEC) as response:
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            body = _bounded_read(response)
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                body = _bounded_read(stream)
        elif encoding != "identity":
            raise ValueError("unsupported catalog encoding")
        catalog = json.loads(body, parse_constant=_finite_float, parse_float=_finite_float)
        if not isinstance(catalog, dict):
            raise ValueError("catalog must be a JSON object")
        return {"ok": True, "catalog": catalog}
    except urllib.error.HTTPError as exc:
        exc.close()
        return {"ok": False, "error": f"models.dev returned HTTP {exc.code}"}
    except (OSError, ValueError, http.client.HTTPException, EOFError, zlib.error, RecursionError) as exc:
        return {"ok": False, "error": str(exc) or type(exc).__name__}


def _preferred_provider(target):
    kind = target.get("kind")
    if kind != "compatible":
        return _PROVIDER_KINDS.get(kind)
    try:
        host = (urllib.parse.urlsplit(target.get("base_url", "")).hostname or "").rstrip(".")
    except ValueError:
        return None
    for domain, provider in _PROVIDER_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return provider
    return None


def _price(models, name):
    entry = models.get(name)
    rates = entry.get("cost") if isinstance(entry, dict) else None
    if not isinstance(rates, dict):
        return None
    price = {}
    for field, key in (("input", "in"), ("output", "out"), ("cache_read", "cache_read"),
                       ("cache_write", "cache_write"), ("cache_write_1h", "cache_write_1h")):
        value = rates.get(field)
        # json integers can exceed double precision's finite range.
        if type(value) in (int, float) and 0 <= value <= sys.float_info.max:
            price[key] = value
    return price if "in" in price and "out" in price else None


def _model_names(model, versions=False):
    base = re.sub(r"-[0-9]{8}$", "", model)
    names = [model, base]
    if versions:
        date_suffix = model[len(base):]
        for alias in (re.sub(r"(?<=\d)\.(?=\d)", "-", base), re.sub(r"(?<=\d)-(?=\d)", ".", base)):
            names.extend((alias + date_suffix, alias))
    return tuple(dict.fromkeys(names))


def _match(providers, fallback_order, preferred, model):
    def candidates():
        if preferred in providers:
            yield providers[preferred], _model_names(model, versions=True)
        prefix, sep, short = model.partition("/")
        if sep and prefix in providers:
            yield providers[prefix], _model_names(short, versions=prefix == preferred)
        names = _model_names(model)
        for provider in fallback_order:
            if provider != preferred:
                yield providers[provider], names

    for models, names in candidates():
        for name in names:
            price = _price(models, name)
            if price is not None:
                return price
    return None


def lookup_prices(catalog: dict, targets) -> dict:
    providers = {key: entry["models"] for key, entry in catalog.items()
                 if isinstance(entry, dict) and isinstance(entry.get("models"), dict)}
    fallback_order = [p for p in dict.fromkeys(("anthropic", "openai", "google", *providers)) if p in providers]
    prices, seen = {}, set()
    missing = []
    for target in targets:
        model = target.get("model")
        if target.get("kind") == "antigravity" and isinstance(model, str):
            model, _ = split_antigravity_model_spec(model)
        if not model_name_ok(model) or model in seen:
            continue
        preferred = _preferred_provider(target)
        price = _match(providers, fallback_order, preferred, model)
        if price is None and not target.get("kind"):
            base, effort = split_antigravity_model_spec(model)
            if effort and model_name_ok(base):
                price = _match(providers, fallback_order, preferred, base)
                if price is not None:
                    if base in seen:
                        continue
                    model = base
        seen.add(model)
        if price is None:
            missing.append(model)
        else:
            prices[model] = price
        if len(seen) == MAX_TARGETS:
            break
    return {"ok": True, "prices": prices, "not_found": missing}


def _settings_targets(settings):
    providers = settings.get("providers", {})
    coordinator = settings.get("coordinator", {})

    def target(model, provider):
        return {"model": model, "kind": provider.get("kind"), "base_url": provider.get("base_url", "")}

    for name in providers:
        provider = provider_entry(settings, name) or {}
        yield target(provider.get("model"), provider)
    provider = provider_entry(settings, coordinator.get("provider")) or {}
    for model in (coordinator.get("model"), settings.get("helpers_model")):
        yield target(model, provider)
    for model in settings.get("prices", {}):
        yield {"model": model}


def fetch_desk_prices(desk: Desk, targets=None) -> dict:
    catalog = fetch_catalog()
    if not catalog["ok"]:
        return catalog
    wanted = list(_settings_targets(desk.settings()) if targets is None else targets)
    try:
        wanted.extend({"model": model} for model in cost.report(desk, days=30)["unpriced_models"])
    except Exception:
        pass  # Historical usage is optional. The settings targets can still be priced.
    return lookup_prices(catalog["catalog"], wanted)
