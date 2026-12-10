"""Pluggable LLM classifier backends for Hansa Auto-Approval.

Two built-in backends:
1. `AgyACPClassifierBackend` (**DEFAULT — Zero-Key**):
   Runs warm, strictly tool-less `agy acp` session(s) under the user's existing Antigravity
   subscription (`HANSA_CLASSIFIER_BYPASS=1`, `PROJECT_MEMORY_MODE=off`, `mcp_servers=[]`):
   - Stage 1 (`fast`): `gemini-4-hydrogen` + `thought_level="low"`
   - Stage 2 (`full`): `gemini-4-neon` + `thought_level="medium"`
   Stateless reviews: the `agy acp` PROCESS stays warm, but every review runs in a FRESH ACP session
   (`max_reviews_per_session=1` by default: the previous session is closed and `session/new` opens a
   clean one), so evidence from one review (possibly injected by an untrusted tool result) never carries
   into a later review of another session or role. The process itself is restarted every
   `max_calls_per_process` reviews (default 20) and after any failure.
2. `HTTPClassifierBackend` (**Opt-in**):
   Stdlib `urllib.request` direct HTTP backend supporting Gemini API (`GEMINI_API_KEY`),
   Anthropic API (`ANTHROPIC_API_KEY`), and any OpenAI-compatible endpoint (DeepSeek, Qwen,
   local Ollama/vLLM). Each request reports its estimated USD cost, whatever its outcome: from the usage the
   provider reported, or a cautious estimate when it reported none. API keys travel only in request headers
   (`x-goog-api-key`, `x-api-key`, `Authorization`), never in the URL. A redirect answer is not followed, so
   those headers and the evidence go to the configured host only: the review fails as a provider error.

Both backends build their prompt with `classifier.build_stage_prompt`, which redacts the evidence (values shaped
like keys and tokens; neither backend redacts it again) and tells the reviewer the request's one-time value
(`nonce`) after the evidence, and both hand the raw answer back to `classifier.classify_approval`,
which reads the verdict against that value. Neither backend reads a verdict itself.

Both name what went wrong with a `classifier.ReviewFailure` of a fixed kind, never with the provider's or the
model's words: no answer (an empty one, a tool call that was cancelled, a turn stopped at a limit) and the
backend's own failures (a timeout, an error from the provider, the process that died). After no answer or a
failure, the `agy acp` backend puts its stage's process away before it raises, and starts warming a new one, so the
classifier's next request meets a new process.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import math
import os
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from ..acp_host.asyncio_compat import LoopLock
from ..acp_host.session_driver import ACPProcessDriver
from .classifier import ReviewFailure, ReviewStage, build_stage_prompt, new_review_nonce

try:
    from acp import RequestError as _ACPRequestError
except Exception:  # noqa: BLE001 - without the ACP package the agy backend cannot start anyway
    _ACPRequestError = None

MIN_WARM_INTERVAL_SEC = 2.0
WARM_UP_TIMEOUT_SEC = 20.0
# ACP stop reasons of a turn that stopped at a limit before it ended.
LIMIT_STOP_REASONS = frozenset({"max_tokens", "max_turn_requests"})


def no_answer_kind(res: dict[str, Any]) -> str:
    """The no-answer kind of one `agy acp` review turn (ACPProcessDriver.prompt's result), or '' if it answered.

    A turn in which the reviewer tried to call a tool is cut short there (`max_tool_calls=0`), so whatever text it
    holds is not an answer. A turn stopped at a limit or cancelled is not one either; nor is empty text."""
    if res.get("hit_max_turns") or int(res.get("tool_calls_count") or 0) > 0:
        return "tool_call_cancelled"
    stop_reason = str(res.get("stop_reason") or "")
    if stop_reason in LIMIT_STOP_REASONS:
        return "turn_limit"
    if stop_reason == "cancelled":
        return "turn_cancelled"
    if not str(res.get("text") or "").strip():
        return "empty_answer"
    return ""


def _agy_failure_kind(exc: BaseException, drv: ACPProcessDriver | None) -> str:
    if isinstance(exc, ReviewFailure):
        return exc.kind
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "backend_timeout"
    if isinstance(exc, (ConnectionError, EOFError, ProcessLookupError, asyncio.IncompleteReadError)):
        return "process_died"
    if _ACPRequestError is not None and isinstance(exc, _ACPRequestError):
        return "provider_error"  # agy answered the request with an error
    if drv is not None and not drv.is_running:
        return "process_died"
    return "backend_error"


def _http_failure_kind(exc: BaseException) -> str:
    if isinstance(exc, ReviewFailure):
        return exc.kind
    if isinstance(exc, urllib.error.HTTPError):  # before URLError: an HTTPError is one
        return "provider_error"
    if isinstance(exc, urllib.error.URLError):
        return "backend_timeout" if isinstance(exc.reason, TimeoutError) else "provider_unreachable"
    if isinstance(exc, TimeoutError):
        return "backend_timeout"
    if isinstance(exc, (http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError)):
        return "provider_error"  # the reply is not what the provider sends
    if isinstance(exc, OSError):  # ConnectionError among them (a dropped connection)
        return "provider_unreachable"
    return "backend_error"


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Answer a redirect with an HTTPError (a provider error) instead of following it: the request, with the
    provider key in its headers and the evidence in its body, never goes to a host the provider's answer names."""

    def _refuse(self, req, fp, code, msg, headers):  # noqa: ANN001 - urllib's handler signature
        if fp is not None:
            fp.close()
        raise urllib.error.HTTPError(req.full_url, code, "redirect not followed", headers, None)

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = _refuse


def _urlopen(req: urllib.request.Request, *, timeout: float):
    """Send one HTTP review request to the configured host only (no redirect is followed)."""
    return urllib.request.build_opener(_RefuseRedirect).open(req, timeout=timeout)


class ClassifierBackend(Protocol):
    async def evaluate(
        self, stage: ReviewStage, evidence_json: str, extra_policy: str = "", *, nonce: str
    ) -> tuple[str, str, float]:
        """Send one review request that tells the reviewer `nonce`, the request's one-time value.

        Return (raw_answer_text, model_name, estimated_cost_usd); the caller reads the verdict from the answer.

        A backend written outside this package must take the `nonce` keyword too and tell it to its reviewer
        after the evidence (`build_stage_prompt(..., nonce=nonce)` does): the service passes it on every call,
        and an answer whose verdict does not give it back is a deny."""
        ...

    async def close(self) -> None:
        ...


class AgyACPClassifierBackend:
    """Zero-Key warm `agy acp` classifier backend (tool-less, isolated per stage)."""

    def __init__(
        self,
        *,
        agy_bin: str,
        cwd: Path,
        env: dict[str, str],
        fast_model: str = "gemini-4-hydrogen",
        fast_thought_level: str = "low",
        full_model: str = "gemini-4-neon",
        full_thought_level: str = "medium",
        max_calls_per_session: int | None = None,
        max_context_tokens: int = 120_000,
        command_override: list[str] | None = None,
        max_reviews_per_session: int = 1,
        max_calls_per_process: int = 20,
        warm_up: bool = False,
        warm_up_timeout_sec: float = WARM_UP_TIMEOUT_SEC,
    ) -> None:
        self.agy_bin = agy_bin
        self.cwd = Path(cwd)
        self.base_env = dict(env)
        self.fast_model = fast_model
        self.fast_thought_level = fast_thought_level
        self.full_model = full_model
        self.full_thought_level = full_thought_level
        # `max_calls_per_session` is the older name of the per-process review cap.
        self.max_calls_per_process = max(1, int(max_calls_per_session if max_calls_per_session is not None
                                                else max_calls_per_process))
        self.max_calls_per_session = self.max_calls_per_process
        self.max_reviews_per_session = max(1, int(max_reviews_per_session))
        self.max_context_tokens = max(10_000, max_context_tokens)
        self._command_override = list(command_override) if command_override is not None else None

        self._drivers: dict[ReviewStage, ACPProcessDriver] = {}
        self._call_counts: dict[ReviewStage, int] = {"fast": 0, "full": 0}  # reviews on the current process
        self._session_counts: dict[ReviewStage, int] = {"fast": 0, "full": 0}  # reviews on the current session
        self._locks: dict[ReviewStage, LoopLock] = {"fast": LoopLock(), "full": LoopLock()}
        self._warm_enabled = warm_up
        self.warm_up_timeout_sec = warm_up_timeout_sec
        self._warm_tasks: dict[ReviewStage, asyncio.Task] = {}
        self._last_warm_start: dict[ReviewStage, float] = {}
        self._reset_lock = LoopLock()
        self._closed = False

    def _stage_spec(self, stage: ReviewStage) -> tuple[str, str]:
        if stage == "fast":
            return self.fast_model, self.fast_thought_level
        return self.full_model, self.full_thought_level

    def stage_model(self, stage: ReviewStage) -> str:
        """The model a stage is configured to review with (named in a failure of that stage)."""
        return self._stage_spec(stage)[0]

    async def _open_session(self, drv: ACPProcessDriver, stage: ReviewStage, system_prompt: str) -> None:
        model, thought = self._stage_spec(stage)
        await drv.new_session(
            cwd=self.cwd,
            mcp_servers=[],
            system_prompt_append=system_prompt,
            model=model,
            thought_level=thought,
            lock_mode="default",
        )
        self._session_counts[stage] = 0

    async def _ensure_process(self, stage: ReviewStage) -> ACPProcessDriver:
        """Return an initialized process under the caller's stage lock. Startup opens no session."""
        drv = self._drivers.get(stage)
        if drv is not None:
            if drv.is_running and self._call_counts[stage] < self.max_calls_per_process:
                return drv
            self._drivers.pop(stage, None)
            self._call_counts[stage] = self._session_counts[stage] = 0
            try:
                await drv.close(terminate_timeout=1.5)
            except BaseException:
                await self._close_evicted(drv)
                raise

        env = dict(self.base_env)
        # Hard-lock: hook_shim denies EVERY tool call when HANSA_CLASSIFIER_BYPASS=1
        env["HANSA_CLASSIFIER_BYPASS"] = "1"
        env["PROJECT_MEMORY_MODE"] = "off"
        env["HANSA_ROLE"] = f"classifier:{stage}"

        cmd = list(self._command_override) if self._command_override is not None else [self.agy_bin, "acp", "--disable-telemetry"]
        drv = ACPProcessDriver(
            command=cmd,
            cwd=self.cwd,
            env=env,
            role=f"classifier:{stage}",
            client_name="hansa-acp-classifier",
            # Any permission request from a classifier session is unconditionally rejected
            on_permission=self._always_deny_permission,
        )
        try:
            await drv.start()
        except BaseException:
            await self._close_evicted(drv)
            raise
        self._drivers[stage] = drv
        self._call_counts[stage] = 0
        self._session_counts[stage] = 0
        return drv

    async def _ensure_driver(self, stage: ReviewStage, system_prompt: str) -> ACPProcessDriver:
        drv = await self._ensure_process(stage)
        if drv.session_id:
            if self._session_counts[stage] < self.max_reviews_per_session and drv.context_used < self.max_context_tokens:
                return drv
            await drv.close_session()
        await self._open_session(drv, stage, system_prompt)
        return drv

    def warm_status(self) -> dict[str, str]:
        status = {}
        for stage in self._locks:
            drv = self._drivers.get(stage)
            task = self._warm_tasks.get(stage)
            if drv is not None and drv.is_running:
                status[stage] = "ready"
            elif task is not None and not task.done():
                status[stage] = "warming"
            else:
                status[stage] = "cold"
        return status

    def schedule_warm_up(self) -> None:
        for stage in self._locks:
            self._schedule_stage(stage)

    def _schedule_stage(self, stage: ReviewStage) -> None:
        if not self._warm_enabled or self._closed or self._reset_lock.locked():
            return
        task = self._warm_tasks.get(stage)
        drv = self._drivers.get(stage)
        if (task is None or task.done()) and (drv is None or not drv.is_running):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._warm_tasks[stage] = loop.create_task(self._warm_stage(stage))

    async def _warm_stage(self, stage: ReviewStage) -> None:
        loop = asyncio.get_running_loop()
        if stage in self._last_warm_start:
            delay = self._last_warm_start[stage] + MIN_WARM_INTERVAL_SEC - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)  # a foreground review can still take the stage lock
        async with self._locks[stage]:
            drv = self._drivers.get(stage)
            if drv is None or not drv.is_running:
                self._last_warm_start[stage] = loop.time()
                try:
                    await asyncio.wait_for(self._ensure_process(stage), timeout=self.warm_up_timeout_sec)
                except Exception:
                    pass  # best effort: the next review retries on demand

    async def _always_deny_permission(self, _ev: Any) -> str | None:
        return None

    @staticmethod
    async def _close_evicted(drv: ACPProcessDriver) -> None:
        # A reset or deadline can cancel the caller while a failed driver is already being reaped.
        closing = asyncio.create_task(drv.close(terminate_timeout=1.0, skip_close_session=True))
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await asyncio.gather(closing, return_exceptions=True)
            raise
        except Exception:
            pass

    async def evaluate(
        self, stage: ReviewStage, evidence_json: str, extra_policy: str = "", *, nonce: str
    ) -> tuple[str, str, float]:
        # The nonce goes in the turn's prompt, never in the session's system prompt: that one stays fixed.
        system_prompt, user_prompt = build_stage_prompt(evidence_json, stage, extra_policy, nonce=nonce)
        async with self._locks[stage]:
            if self._closed:
                raise RuntimeError("Classifier backend is closed")
            drv: ACPProcessDriver | None = None
            try:
                drv = await self._ensure_driver(stage, system_prompt)
                res = await drv.prompt(user_prompt, origin="system", max_tool_calls=0)
                model_name = str(res.get("model") or self.stage_model(stage))
                if kind := no_answer_kind(res):
                    # No answer: the process may be stuck in the same state (a tool call it keeps trying, an empty
                    # reply), so it is put away below like a failed one and the next request meets a new process.
                    raise ReviewFailure(kind, stage=stage, model=model_name)
            except BaseException as exc:
                # Timeout/cancellation/EOF/no answer can leave `agy acp` wedged mid-prompt.
                # Evict synchronously before teardown so the next call gets a clean process.
                kind = _agy_failure_kind(exc, drv)
                evicted = self._drivers.pop(stage, None)
                self._call_counts[stage] = self._session_counts[stage] = 0
                try:
                    if evicted is not None:
                        await self._close_evicted(evicted)
                finally:
                    self._schedule_stage(stage)
                if isinstance(exc, Exception) and not isinstance(exc, ReviewFailure):
                    raise ReviewFailure(kind, stage=stage, model=self.stage_model(stage)) from exc
                raise
            self._call_counts[stage] += 1
            self._session_counts[stage] += 1
            return str(res.get("text") or ""), model_name, 0.0

    async def reset(self, *, env: dict[str, str] | None = None) -> None:
        """Drop both stages' warm `agy acp` processes (after an account switch), so the next review of each
        stage spawns a fresh process with env (when given) and its refreshed credentials.

        Each stage is reset under its own lock, so a review in flight finishes on its old process first; a
        failing close never stops the reset."""
        async with self._reset_lock:
            if env is not None:
                self.base_env = dict(env)
            tasks = [task for task in self._warm_tasks.values() if not task.done()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._warm_tasks.clear()
            self._last_warm_start.clear()
            for stage in self._locks:
                async with self._locks[stage]:
                    drv = self._drivers.pop(stage, None)
                    self._call_counts[stage] = self._session_counts[stage] = 0
                    if drv is not None:
                        try:
                            await drv.close(terminate_timeout=1.5)
                        except Exception:  # noqa: BLE001 - a failing close never stops the reset
                            pass

    async def close(self) -> None:
        self._closed = True
        await self.reset()


# Approximate list prices (USD per 1M tokens: input, output) for the daily review budget; a model not listed here
# is priced at _DEFAULT_HTTP_PRICE.
_HTTP_PRICES: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-4-5": (3.00, 15.00),
}
_DEFAULT_HTTP_PRICE: tuple[float, float] = (0.20, 0.80)
# A stage's output allowance (the request's max_tokens): the most output tokens it can be billed for.
_HTTP_MAX_TOKENS: dict[str, int] = {"fast": 256, "full": 512}
# For a request that reported no usage, every this many bytes of prompt count as one input token: fewer bytes per
# token than tokenizers take for English text or code (about four), and about one token per CJK character.
_ESTIMATE_BYTES_PER_TOKEN = 3
# The usage fields each provider reports: (input token fields, output token fields). Anthropic's cache writes and
# reads count as input at the full input price, Gemini's thinking tokens as output.
_USAGE_FIELDS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    "gemini": ("usageMetadata", ("promptTokenCount",), ("candidatesTokenCount", "thoughtsTokenCount")),
    "anthropic": ("usage", ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"),
                  ("output_tokens",)),
    "openai_compatible": ("usage", ("prompt_tokens",), ("completion_tokens",)),
}


def _estimate_http_cost(model: str, in_tokens: int, out_tokens: int) -> float:
    in_p, out_p = _DEFAULT_HTTP_PRICE
    for prefix, rates in _HTTP_PRICES.items():
        if model.startswith(prefix):
            in_p, out_p = rates
            break
    return (in_tokens * in_p + out_tokens * out_p) / 1_000_000.0


def _estimate_unreported_cost(model: str, system_prompt: str, user_prompt: str, max_tokens: int) -> float:
    """A cautious cost for a request that went out and reported no usage (a timeout before any answer, an answer
    without usage): its system and user prompt at one input token per _ESTIMATE_BYTES_PER_TOKEN bytes of UTF-8,
    rounded up, and the stage's whole output allowance as output, at the model's price (_estimate_http_cost)."""
    in_bytes = len(system_prompt.encode("utf-8")) + len(user_prompt.encode("utf-8"))
    in_tokens = -(-in_bytes // _ESTIMATE_BYTES_PER_TOKEN)
    return _estimate_http_cost(model, in_tokens, max_tokens)


class _MalformedUsage(ValueError):
    """A provider's answer holds a usage block that is not one: the request fails (backend_error)."""


def _reported_tokens(data: object, provider: str) -> tuple[int, int] | None:
    """The input and output tokens a provider's answer reports, or None when it reports no usage (no usage block, a
    null one, or one with none of its token fields). A usage block that is there but malformed (not an object, or a
    token count that is not a finite non-negative number) raises _MalformedUsage."""
    usage_key, in_fields, out_fields = _USAGE_FIELDS.get(provider, _USAGE_FIELDS["openai_compatible"])
    usage = data.get(usage_key) if isinstance(data, dict) else None
    if usage is None:
        return None
    if not isinstance(usage, dict):
        raise _MalformedUsage("the usage block is not an object")
    if not any(f in usage for f in (*in_fields, *out_fields)):
        return None
    totals = []
    for fields in (in_fields, out_fields):
        total = 0
        for name in fields:
            value = usage.get(name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise _MalformedUsage("a token count is not a finite non-negative number")
            total += int(value)
        totals.append(total)
    return totals[0], totals[1]


def _never_sent(exc: BaseException) -> bool:
    """Whether a failed request never reached the provider (the connection was refused, or the host name did not
    resolve): nothing can have been billed for it."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


class HTTPClassifierBackend:
    """Opt-in direct HTTP classifier backend (Gemini / Anthropic / OpenAI-compatible).

    Every request that may have been billed reports its cost, whatever its outcome: an answer returns it, and a
    failure carries it on the ReviewFailure it raises (`cost_usd`). The cost comes from the usage the provider
    reported; a request that went out and reported none (a timeout before any answer, an answer without usage)
    costs a cautious estimate (_estimate_unreported_cost). An answer whose usage block is there but malformed
    fails the request (backend_error) and costs the estimate too. An error status from the provider, and a request that
    never went out (no key, the connection refused, a host name that did not resolve), cost nothing."""

    def __init__(
        self,
        *,
        provider: str = "gemini",
        fast_model: str = "gemini-2.5-flash-lite",
        full_model: str = "gemini-2.5-flash",
        base_url: str = "",
        api_key_env: str = "",
        timeout_sec: float = 12.0,
    ) -> None:
        self.provider = provider
        self.fast_model = fast_model
        self.full_model = full_model
        self.base_url = base_url.rstrip("/")
        self.api_key_env = api_key_env
        self.timeout_sec = timeout_sec

    def stage_model(self, stage: ReviewStage) -> str:
        """The model a stage is configured to review with (named in a failure of that stage)."""
        return self.fast_model if stage == "fast" else self.full_model

    def unreported_call_cost(self, stage: ReviewStage, evidence_json: str, extra_policy: str = "") -> float:
        """The cautious estimate for one request of `stage` on this evidence that reports no usage: what the service
        counts for a request the review's deadline cut off while it was out."""
        system_prompt, user_prompt = build_stage_prompt(evidence_json, stage, extra_policy, nonce=new_review_nonce())
        return _estimate_unreported_cost(self.stage_model(stage), system_prompt, user_prompt,
                                         _HTTP_MAX_TOKENS.get(stage, _HTTP_MAX_TOKENS["full"]))

    def _api_key(self) -> str:
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        defaults = {
            "gemini": "GEMINI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "openai_compatible": "OPENAI_API_KEY",
        }
        return os.environ.get(defaults.get(self.provider, ""), "")

    def _request(self, model: str, system_prompt: str, user_prompt: str, max_tokens: int) -> urllib.request.Request:
        key = self._api_key()
        if self.provider == "gemini":
            if not key:
                raise RuntimeError("GEMINI_API_KEY is not set for HTTP Gemini classifier")
            base = self.base_url or "https://generativelanguage.googleapis.com/v1beta"
            url = f"{base}/models/{model}:generateContent"  # the key goes in a header, never the URL
            body: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": max_tokens,
                    "responseMimeType": "application/json",
                },
            }
            headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        elif self.provider == "anthropic":
            if not key:
                raise RuntimeError("ANTHROPIC_API_KEY is not set for HTTP Anthropic classifier")
            base = self.base_url or "https://api.anthropic.com"
            url = f"{base}/v1/messages"
            body = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": 0.0,
                "system": [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
                "messages": [{"role": "user", "content": user_prompt}],
            }
            headers = {
                "Content-Type": "application/json",
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            }
        else:  # openai_compatible (OpenAI, DeepSeek, Qwen, local Ollama/vLLM)
            base = self.base_url or "https://api.openai.com/v1"
            url = f"{base}/chat/completions"
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            body = {
                "model": model,
                "temperature": 0.0,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        return urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")

    def _answer_text(self, data: Any, stage: ReviewStage, model: str) -> str:
        """The reviewer's text in a provider's answer; a turn stopped at the output limit raises turn_limit."""
        if self.provider == "gemini":
            candidate = (data.get("candidates") or [{}])[0]
            if candidate.get("finishReason") == "MAX_TOKENS":
                raise ReviewFailure("turn_limit", stage=stage, model=model)
            parts = (candidate.get("content") or {}).get("parts") or []
            return "".join(str(p.get("text") or "") for p in parts)
        if self.provider == "anthropic":
            if data.get("stop_reason") == "max_tokens":
                raise ReviewFailure("turn_limit", stage=stage, model=model)
            blocks = data.get("content") or []
            return "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
        choice = (data.get("choices") or [{}])[0]
        if choice.get("finish_reason") == "length":
            raise ReviewFailure("turn_limit", stage=stage, model=model)
        return str((choice.get("message") or {}).get("content") or "")

    def _call_sync(self, stage: ReviewStage, evidence_json: str, extra_policy: str, nonce: str) -> tuple[str, str, float]:
        # build_stage_prompt redacts the evidence (for every backend) and adds the nonce after it, in the user
        # prompt; the system prompt stays fixed (and cached).
        system_prompt, user_prompt = build_stage_prompt(evidence_json, stage, extra_policy, nonce=nonce)
        model = self.stage_model(stage)
        max_tokens = _HTTP_MAX_TOKENS.get(stage, _HTTP_MAX_TOKENS["full"])
        req = self._request(model, system_prompt, user_prompt, max_tokens)  # raises before sending: nothing billed
        estimate = _estimate_unreported_cost(model, system_prompt, user_prompt, max_tokens)
        try:
            with _urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError:
            raise  # an error status from the provider: not billed, and it reports no usage
        except Exception as exc:  # noqa: BLE001 - named by kind in evaluate, with what the request may have cost
            if _never_sent(exc):
                raise
            raise ReviewFailure(_http_failure_kind(exc), stage=stage, model=model, cost_usd=estimate) from exc
        try:
            tokens = _reported_tokens(data, self.provider)
        except _MalformedUsage as exc:  # billed, but the answer is not one the provider sends: no verdict from it
            raise ReviewFailure("backend_error", stage=stage, model=model, cost_usd=estimate) from exc
        cost = estimate if tokens is None else _estimate_http_cost(model, *tokens)
        try:
            text = self._answer_text(data, stage, model)
        except ReviewFailure as exc:
            exc.cost_usd = cost  # billed though it holds no verdict (a turn stopped at the output limit)
            raise
        except Exception as exc:  # noqa: BLE001 - an answer of a shape the provider does not send
            raise ReviewFailure(_http_failure_kind(exc), stage=stage, model=model, cost_usd=cost) from exc
        return text, model, cost

    async def evaluate(
        self, stage: ReviewStage, evidence_json: str, extra_policy: str = "", *, nonce: str
    ) -> tuple[str, str, float]:
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(None, self._call_sync, stage, evidence_json, extra_policy, nonce)
        except ReviewFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - named by kind; the provider's own words stay out of it
            raise ReviewFailure(_http_failure_kind(exc), stage=stage, model=self.stage_model(stage)) from exc

    async def close(self) -> None:
        return None
