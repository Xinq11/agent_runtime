"""OpenAI-compatible streaming LLM provider with safe transient retries and cache telemetry."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
import time
from typing import Any, Optional, Sequence

import httpx

from agent_runtime.framework.core.capacity import CapacityExceeded
from agent_runtime.framework.core.config import log_event, ModelSettings
from agent_runtime.framework.core.contracts import (
    ExecutionContext,
    Message,
    ModelNotConfiguredError,
    ToolCall,
    TruncatedToolRequest,
)
from agent_runtime.framework.core.model_step import (
    wire_message,
    wire_spec,
)


_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SEC = 10.0


class _UpstreamCircuitBreaker:
    """Lightweight consecutive-failure breaker protecting run slots from upstream LLM outages."""

    def __init__(self, failure_threshold: int = 5, cooldown_sec: float = 15.0) -> None:
        self.failure_threshold = max(0, int(failure_threshold))
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self._consecutive_failures = 0
        self._open_until = 0.0

    def remaining_cooldown(self) -> float:
        if self.failure_threshold <= 0:
            return 0.0
        remaining = self._open_until - time.monotonic()
        return remaining if remaining > 0 else 0.0

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._open_until = 0.0

    def record_failure(self) -> bool:
        if self.failure_threshold <= 0:
            return False
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._open_until = time.monotonic() + self.cooldown_sec
            return True
        return False


class OpenAICompatibleProvider:
    """Streaming OpenAI-compatible provider (Qwen / OpenAI / self-hosted gateways)."""

    def __init__(
        self,
        client: Optional[httpx.AsyncClient],
        obs: Any,
        *,
        store=None,
        access_controller=None,
        settings: Optional[ModelSettings] = None,
        max_retries: Optional[int] = None,
        retry_base_delay_sec: float = 0.5,
        timeout_sec: Optional[float] = None,
        circuit_failure_threshold: Optional[int] = None,
        circuit_cooldown_sec: Optional[float] = None,
    ) -> None:
        self.config = settings or ModelSettings(os.getenv("LLM_API_KEY", ""))
        self.store = store
        self.access_controller = access_controller
        self.client = client
        self.obs = obs
        self.max_retries = (
            max(0, int(max_retries))
            if max_retries is not None
            else max(0, int(os.getenv("AGENT_LLM_MAX_RETRIES", "2")))
        )
        self.retry_base_delay_sec = max(0.0, float(retry_base_delay_sec))
        self.timeout_sec = (
            max(1.0, float(timeout_sec))
            if timeout_sec is not None
            else max(1.0, float(os.getenv("AGENT_LLM_TIMEOUT_SEC", "90")))
        )
        threshold = (
            circuit_failure_threshold
            if circuit_failure_threshold is not None
            else int(os.getenv("AGENT_LLM_CIRCUIT_FAILURES", "5"))
        )
        cooldown = (
            circuit_cooldown_sec
            if circuit_cooldown_sec is not None
            else float(os.getenv("AGENT_LLM_CIRCUIT_COOLDOWN_SEC", "15"))
        )
        self._circuit = _UpstreamCircuitBreaker(threshold, cooldown)

    @asynccontextmanager
    async def _http_client(self):
        if self.client is not None:
            yield self.client
            return
        async with httpx.AsyncClient(follow_redirects=False) as temp_client:
            yield temp_client

    def _log(self, event, ctx, **fields):
        log_event(self.obs, event, ctx.trace_id, ctx.thread_id, **fields)

    def _retry_delay(self, attempt: int, response: Optional[httpx.Response] = None) -> float:
        if response is not None:
            raw = response.headers.get("Retry-After")
            if raw:
                try:
                    return max(0.0, min(_MAX_RETRY_AFTER_SEC, float(raw)))
                except ValueError:
                    pass
        return min(_MAX_RETRY_AFTER_SEC, self.retry_base_delay_sec * (2 ** attempt))

    async def _wire_messages(self, messages, ctx):
        from agent_runtime.framework.core.security import enforce_check
        from agent_runtime.framework.core.security.models import workspace_resource
        from agent_runtime.infra.vision import image_data_url

        result = []
        pending_images = []
        for message in messages:
            if message.role != "tool" and pending_images:
                result.append({"role": "user", "content": pending_images})
                pending_images = []
            wire = wire_message(message)
            result.append(wire)
            if message.metadata.get("trace_id", ctx.trace_id) != ctx.trace_id:
                continue
            blocks = []
            for ref in message.metadata.get("visuals", ()):
                path = ref["path"]
                if self.access_controller:
                    await enforce_check(
                        self.access_controller,
                        ctx.auth_scope,
                        "artifact:read",
                        workspace_resource(ctx.thread_id, path),
                    )
                digest = ref["sha256"]
                raw, record, error = await asyncio.to_thread(self.store.read_workspace_bytes, ctx.thread_id, path,
                                                             sha256=digest if path.startswith("uploads/") else None)
                if error:
                    blocks.append({"type": "text", "text": f"[附件已不可用: {path}]"})
                    continue
                if digest and digest != record.sha256:
                    blocks.append({"type": "text", "text": f"[附件已更新，请重新读取 {path}]"})
                    continue
                try:
                    url = await asyncio.to_thread(image_data_url, raw, page=ref.get("page"))
                except (ValueError, OSError) as exc:
                    blocks.append({"type": "text", "text": f"[附件读取失败: {path}，{exc}]"})
                    continue
                if "page" in ref:
                    blocks.append({"type": "text", "text": f"{path} 第 {ref['page']} 页原图"})
                blocks.append({"type": "image_url", "image_url": {"url": url}})
            if blocks and message.role == "user":
                wire["content"] = [{"type": "text", "text": message.content}, *blocks]
            elif message.role == "tool":
                pending_images.extend(blocks)
        if pending_images:
            result.append({"role": "user", "content": pending_images})
        return result

    async def generate(
        self,
        *,
        messages: Sequence[Message],
        tool_specs: Sequence[Any],
        ctx: ExecutionContext,
        tool_choice: Optional[str] = None,
    ) -> Message:
        cfg = self.config
        if not cfg.api_key:
            raise ModelNotConfiguredError(
                "未配置模型 API Key，请在 .env 设置 LLM_API_KEY后再对话。"
            )
        remaining = self._circuit.remaining_cooldown()
        if remaining > 0:
            self._log("llm_circuit_rejected", ctx, mode=cfg.effective, cooldown_remaining_sec=round(remaining, 2))
            raise CapacityExceeded(f"上游模型服务暂不可用（熔断保护中，约 {max(1, int(remaining))}s 后重试）")

        mode = cfg.effective
        effective_model = ctx.model_name or cfg.model
        payload: dict = {
            "model": effective_model,
            "messages": await self._wire_messages(messages, ctx),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tool_specs:
            payload["tools"] = [wire_spec(s) for s in tool_specs]
            if tool_choice:
                payload["tool_choice"] = tool_choice

        for attempt in range(self.max_retries + 1):
            ctx.prompt_tokens = None
            if ctx.check_cancelled():
                raise asyncio.CancelledError("Run cancelled before LLM request")
            start = time.monotonic()
            content, reasoning = [], []
            fragments: dict[int, dict[str, str]] = {}
            first, emitted_any = True, False
            finish_reason = None
            try:
                async with self._http_client() as client:
                    async with client.stream(
                        "POST",
                        cfg.base_url + "/chat/completions",
                        json=payload,
                        headers={"Authorization": "Bearer " + cfg.api_key},
                        timeout=self.timeout_sec,
                    ) as resp:
                        resp.raise_for_status()
                        async for line in resp.aiter_lines():
                            if ctx.check_cancelled():
                                raise asyncio.CancelledError("Run cancelled during LLM stream")
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if raw == "[DONE]":
                                break
                            packet = json.loads(raw)
                            if packet.get("error"):
                                raise ValueError("model reported a streaming error")
                            usage = packet.get("usage")
                            if usage:
                                prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                                if usage.get("prompt_tokens") is not None:
                                    ctx.prompt_tokens = prompt_tokens
                                completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                                ctx.record_run_tokens(prompt_tokens + completion_tokens)
                                cache_read = int(
                                    usage.get(
                                        "prompt_cache_hit_tokens",
                                        (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                                    )
                                    or 0
                                )
                                self._log("llm_usage", ctx, mode=mode, input_tokens=prompt_tokens,
                                          output_tokens=completion_tokens, cache_tokens=cache_read)
                            for choice in packet.get("choices", []):
                                delta = choice.get("delta") or {}
                                if first and any(delta.get(k) for k in ("content", "reasoning_content", "tool_calls")):
                                    self._log("llm_first_token", ctx, mode=mode, elapsed_sec=time.monotonic() - start)
                                    first = False
                                if delta.get("reasoning_content"):
                                    reasoning.append(delta["reasoning_content"])
                                if delta.get("content"):
                                    safe_piece = delta["content"]
                                    if safe_piece:
                                        content.append(safe_piece)
                                        emitted_any = True
                                        if ctx.depth == 0:
                                            await ctx.emit("token", {"text": safe_piece})
                                for part in delta.get("tool_calls") or []:
                                    item = fragments.setdefault(part["index"], {"id": "", "name": "", "args": ""})
                                    fn = part.get("function") or {}
                                    item["id"] += part.get("id") or ""
                                    item["name"] += fn.get("name") or ""
                                    item["args"] += fn.get("arguments") or ""
                                if choice.get("finish_reason") is not None:
                                    finish_reason = choice["finish_reason"]
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code if exc.response is not None else 0
                if (
                    not emitted_any
                    and status_code in _RETRYABLE_STATUS_CODES
                    and attempt < self.max_retries
                ):
                    reason = f"http_{status_code}"
                    self._log("llm_retry", ctx, mode=mode, reason=reason, attempt=attempt + 1)
                    delay = self._retry_delay(attempt, exc.response)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                if status_code in _RETRYABLE_STATUS_CODES and self._circuit.record_failure():
                    self._log("llm_circuit_open", ctx, mode=mode, reason=f"http_{status_code}")
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                if not emitted_any and attempt < self.max_retries:
                    reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
                    self._log("llm_retry", ctx, mode=mode, reason=reason, attempt=attempt + 1)
                    delay = self._retry_delay(attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                if self._circuit.record_failure():
                    reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
                    self._log("llm_circuit_open", ctx, mode=mode, reason=reason)
                raise

            self._circuit.record_success()

            if finish_reason == "length" and fragments and not content:
                raise TruncatedToolRequest("incomplete model response: tool calls exceeded output limit")
            if finish_reason not in ("stop", "tool_calls"):
                raise ValueError("incomplete model response")
            calls = []
            for _, c in sorted(fragments.items()):
                raw_args = c["args"] or "{}"
                try:
                    parsed_args = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    parsed_args = {"__invalid_json__": raw_args[:500], "__json_error__": exc.msg}
                calls.append(ToolCall(c["id"], c["name"], parsed_args))
            final_text = "".join(content)
            return Message(
                "assistant",
                final_text,
                calls,
                metadata={"reasoning_content": "".join(reasoning)} if calls and reasoning else {},
            )

        raise RuntimeError("unreachable retry loop exit")
