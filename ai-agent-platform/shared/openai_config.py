from __future__ import annotations

import os
import time
from typing import Any

import structlog
from openai import AsyncOpenAI
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

MODEL_PRIMARY: str = "gpt-4o"
MODEL_FAST: str = "gpt-4o-mini"

_logger = structlog.get_logger("openai_config")
_client: AsyncOpenAI | None = None


def get_openai_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        api_key: str = os.environ.get("OPENAI_API_KEY", "").strip()
        organization: str = os.environ.get("OPENAI_ORG_ID", "").strip()
        if not api_key:
            raise ValueError("OPENAI_API_KEY is required.")
        _client = AsyncOpenAI(api_key=api_key, organization=organization or None)
    return _client


@retry(
    reraise=True,
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
    retry=retry_if_exception_type(Exception),
)
async def _chat_with_retry(
    *,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int | None,
    tools: list[dict[str, Any]] | None,
    tool_choice: str | dict[str, Any] | None,
) -> Any:
    client: AsyncOpenAI = get_openai_client()
    request_payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        request_payload["max_tokens"] = max_tokens
    if tools:
        request_payload["tools"] = tools
    if tool_choice is not None:
        request_payload["tool_choice"] = tool_choice
    return await client.chat.completions.create(**request_payload)


async def chat(
    *,
    messages: list[dict[str, str]],
    model: str = MODEL_PRIMARY,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not messages:
        raise ValueError("messages must not be empty.")
    started_at: float = time.perf_counter()
    _logger.info(
        "openai_call_started",
        model=model,
        message_count=len(messages),
        has_tools=bool(tools),
    )
    try:
        response: Any = await _chat_with_retry(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
        )
        elapsed_ms: int = int((time.perf_counter() - started_at) * 1000)
        usage: Any = getattr(response, "usage", None)
        tokens_prompt: int = int(getattr(usage, "prompt_tokens", 0) or 0)
        tokens_completion: int = int(getattr(usage, "completion_tokens", 0) or 0)
        tokens_total: int = int(getattr(usage, "total_tokens", tokens_prompt + tokens_completion) or 0)
        _logger.info(
            "openai_call_succeeded",
            model=model,
            latency_ms=elapsed_ms,
            prompt_tokens=tokens_prompt,
            completion_tokens=tokens_completion,
            total_tokens=tokens_total,
        )
        return {
            "status": "ok",
            "model": model,
            "latency_ms": elapsed_ms,
            "usage": {
                "prompt_tokens": tokens_prompt,
                "completion_tokens": tokens_completion,
                "total_tokens": tokens_total,
            },
            "response": response.model_dump(),
        }
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
        _logger.exception(
            "openai_call_failed",
            model=model,
            latency_ms=elapsed_ms,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise

