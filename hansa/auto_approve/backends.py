"""Pluggable LLM classifier backends for Hansa Auto-Approval.

Two built-in backends:
1. `AgyACPClassifierBackend` (**DEFAULT — Zero-Key**):
   Runs warm, strictly tool-less `agy acp` session(s) under the user's existing Antigravity
   subscription (`HANSA_CLASSIFIER_BYPASS=1`, `PROJECT_MEMORY_MODE=off`, `mcp_servers=[]`):
   - Stage 1 (`fast`): `gemini-4-hydrogen` + `thought_level="low"`
   - Stage 2 (`full`): `gemini-4-neon` + `thought_level="medium"` (lazy-started only when Stage 1 flags)
   Automatically rotates each session every `max_calls_per_session` (default 20) calls to
   prevent context accumulation while preserving prompt cache on the static REVIEW_POLICY.
2. `HTTPClassifierBackend` (**Opt-in**):
   Stdlib `urllib.request` direct HTTP backend supporting Gemini API (`GEMINI_API_KEY`),
   Anthropic API (`ANTHROPIC_API_KEY`), and any OpenAI-compatible endpoint (DeepSeek, Qwen,
   local Ollama/vLLM) with exact token/USD estimation.
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from ..acp_host.session_driver import ACPProcessDriver
from .classifier import ReviewStage, build_stage_prompt


class ClassifierBackend(Protocol):
    async def evaluate(self, stage: ReviewStage, evidence_json: str, extra_policy: str = "") -> tuple[str, str, float]:
        """Return (raw_json_text, model_name, estimated_cost_usd)."""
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
        max_calls_per_session: int = 8,
        max_context_tokens: int = 120_000,
        command_override: list[str] | None = None,
    ) -> None:
        self.agy_bin = agy_bin
        self.cwd = Path(cwd)
        self.base_env = dict(env)
        self.fast_model = fast_model
        self.fast_thought_level = fast_thought_level
        self.full_model = full_model
        self.full_thought_level = full_thought_level
        self.max_calls_per_session = max(1, max_calls_per_session)
        self.max_context_tokens = max(10_000, max_context_tokens)
        self._command_override = list(command_override) if command_override is not None else None

        self._drivers: dict[ReviewStage, ACPProcessDriver] = {}
        self._call_counts: dict[ReviewStage, int] = {"fast": 0, "full": 0}
        self._locks: dict[ReviewStage, asyncio.Lock] = {"fast": asyncio.Lock(), "full": asyncio.Lock()}

    def _stage_spec(self, stage: ReviewStage) -> tuple[str, str]:
        if stage == "fast":
            return self.fast_model, self.fast_thought_level
        return self.full_model, self.full_thought_level

    async def _ensure_driver(self, stage: ReviewStage, system_prompt: str) -> ACPProcessDriver:
        drv = self._drivers.get(stage)
        model, thought = self._stage_spec(stage)
        if (
            drv is not None
            and drv.is_running
            and self._call_counts[stage] < self.max_calls_per_session
            and drv.context_used < self.max_context_tokens
        ):
            return drv

        if drv is not None:
            self._drivers.pop(stage, None)
            self._call_counts[stage] = 0
            await drv.close(terminate_timeout=1.5)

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
            await drv.new_session(
                cwd=self.cwd,
                mcp_servers=[],
                system_prompt_append=system_prompt,
                model=model,
                thought_level=thought,
                lock_mode="default",
            )
        except BaseException:
            try:
                await drv.close(terminate_timeout=1.0, skip_close_session=True)
            except BaseException:
                pass
            raise
        self._drivers[stage] = drv
        self._call_counts[stage] = 0
        return drv

    async def _always_deny_permission(self, _ev: Any) -> str | None:
        return None

    async def evaluate(self, stage: ReviewStage, evidence_json: str, extra_policy: str = "") -> tuple[str, str, float]:
        system_prompt, user_prompt = build_stage_prompt(evidence_json, stage, extra_policy)
        async with self._locks[stage]:
            drv = await self._ensure_driver(stage, system_prompt)
            try:
                res = await drv.prompt(user_prompt, origin="system", max_tool_calls=0)
            except BaseException:
                # Timeout/cancellation/EOF can leave `agy acp` wedged mid-prompt.
                # Evict synchronously before teardown so the next call gets a clean process.
                if self._drivers.get(stage) is drv:
                    self._drivers.pop(stage, None)
                    self._call_counts[stage] = 0
                try:
                    await drv.close(terminate_timeout=1.0, skip_close_session=True)
                except BaseException:
                    pass
                raise
            self._call_counts[stage] += 1
            model_name = res.get("model") or self._stage_spec(stage)[0]
            return str(res.get("text") or ""), str(model_name), 0.0

    async def close(self) -> None:
        for stage in ("fast", "full"):
            async with self._locks[stage]:
                drv = self._drivers.pop(stage, None)
                self._call_counts[stage] = 0
                if drv is not None:
                    try:
                        await drv.close()
                    except BaseException:
                        pass
        self._drivers.clear()


# Approximate list prices (USD per 1M tokens) for HTTP budget guardrails
_HTTP_PRICES: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-4-5": (3.00, 15.00),
}


def _estimate_http_cost(model: str, in_tokens: int, out_tokens: int) -> float:
    in_p, out_p = (0.20, 0.80)
    for prefix, rates in _HTTP_PRICES.items():
        if model.startswith(prefix):
            in_p, out_p = rates
            break
    return (in_tokens * in_p + out_tokens * out_p) / 1_000_000.0


class HTTPClassifierBackend:
    """Opt-in direct HTTP classifier backend (Gemini / Anthropic / OpenAI-compatible)."""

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

    def _api_key(self) -> str:
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        defaults = {
            "gemini": "GEMINI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "openai_compatible": "OPENAI_API_KEY",
        }
        return os.environ.get(defaults.get(self.provider, ""), "")

    def _call_sync(self, stage: ReviewStage, evidence_json: str, extra_policy: str) -> tuple[str, str, float]:
        system_prompt, user_prompt = build_stage_prompt(evidence_json, stage, extra_policy)
        model = self.fast_model if stage == "fast" else self.full_model
        key = self._api_key()
        max_tokens = 256 if stage == "fast" else 512

        if self.provider == "gemini":
            if not key:
                raise RuntimeError("GEMINI_API_KEY is not set for HTTP Gemini classifier")
            base = self.base_url or "https://generativelanguage.googleapis.com/v1beta"
            url = f"{base}/models/{model}:generateContent?key={key}"
            body = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.0,
                    "maxOutputTokens": max_tokens,
                    "responseMimeType": "application/json",
                },
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parts = (((data.get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
            text = "".join(str(p.get("text") or "") for p in parts)
            usage = data.get("usageMetadata") or {}
            cost = _estimate_http_cost(
                model,
                int(usage.get("promptTokenCount") or 0),
                int(usage.get("candidatesTokenCount") or 0),
            )
            return text, model, cost

        if self.provider == "anthropic":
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
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            blocks = data.get("content") or []
            text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
            usage = data.get("usage") or {}
            cost = _estimate_http_cost(
                model,
                int(usage.get("input_tokens") or 0),
                int(usage.get("output_tokens") or 0),
            )
            return text, model, cost

        # openai_compatible (OpenAI, DeepSeek, Qwen, local Ollama/vLLM)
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
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
        usage = data.get("usage") or {}
        cost = _estimate_http_cost(
            model,
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
        )
        return text, model, cost

    async def evaluate(self, stage: ReviewStage, evidence_json: str, extra_policy: str = "") -> tuple[str, str, float]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._call_sync, stage, evidence_json, extra_policy)

    async def close(self) -> None:
        return None
