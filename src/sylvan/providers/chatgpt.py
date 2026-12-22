"""Run Sylvan's requests on your ChatGPT plan (``chatgpt:<model>``) through OpenAI's Responses API.

See chatgpt_auth for the sign-in. The request shape follows OpenAI's rules for this route: ``store: false``,
``stream: true``, the whole history in ``input``, tools in an ``additional_tools`` item, no sampling parameters.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Optional

import httpx

from sylvan import telemetry
from sylvan.providers import ModelSpec, PlanUnavailable, chatgpt_auth
from sylvan.providers import usage as usage_ledger
from sylvan.providers.chat import _JSON_NOTE, ProviderError, _http
from sylvan.providers.translate import (
    build_response,
    config_value,
    image_data_url,
    normalize_contents,
    parse_tool_args,
    strip_json_fences,
    system_text,
    to_neutral,
    tools_from_config,
)

RESPONSES_URL = f"{chatgpt_auth.API_BASE}/responses"
REASONING_KEY = "_chatgpt_reasoning"  # where a step's encrypted reasoning rides on its first tool call
_LIMIT_CODES = frozenset({"subscription_sharing_usage_limit_exceeded", "rate_limit_exceeded", "insufficient_quota"})
_RETRY_CODES = frozenset({"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
                          "server_error", "server_is_overloaded", "slow_down"})
LIMIT_MESSAGE = ("Your ChatGPT plan's limit, or the share of it you gave Sylvan, is used up for now. "
                 f"See {chatgpt_auth.USAGE_URL}")


def _effort(config: Any) -> Optional[str]:
    """Reasoning effort; None keeps the model's own default (normal steps)."""
    level = getattr(config_value(config, "thinking_config"), "thinking_level", None)
    name = str(getattr(level, "value", level) or "").upper()
    return {"HIGH": "high", "LOW": "low", "MINIMAL": "low"}.get(name)


def build_input(neutral: list[dict[str, Any]], tools: list[dict[str, Any]], with_reasoning: bool = True) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if tools:
        items.append({"type": "additional_tools", "role": "developer", "tools": [
            {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"],
             "strict": False} for t in tools]})
    for msg in neutral:
        if msg["role"] == "tool":
            items.append({"type": "function_call_output", "call_id": msg["tool_call_id"],
                          "output": "".join(b.get("text", "") for b in msg["content"])})
        elif msg["role"] == "assistant":
            calls = msg.get("tool_calls") or []
            if with_reasoning:
                for call in calls:
                    items.extend((call.get("extra") or {}).get(REASONING_KEY) or [])
            text = "\n".join(b["text"] for b in msg["content"] if b["type"] == "text")
            if text:
                items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
            for call in calls:
                items.append({"type": "function_call", "call_id": call["id"], "name": call["name"],
                              "arguments": json.dumps(call["args"], ensure_ascii=False)})
        else:
            items.append({"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": b["text"]} if b["type"] == "text"
                else {"type": "input_image", "image_url": image_data_url(b)} for b in msg["content"]]})
    return items


def _failure(status: int, code: str, message: str, param: str = "") -> Exception:
    """Turn OpenAI's error into: plan not usable now, worth a retry, or a real bug in the request."""
    if code in _LIMIT_CODES or status == 429:
        return PlanUnavailable("chatgpt", LIMIT_MESSAGE)
    if code in _RETRY_CODES or status >= 500:
        return ProviderError("chatgpt", max(status, 503), f"{code} {message}".strip())
    if status in (401, 403):
        return PlanUnavailable("chatgpt", f"OpenAI did not accept your ChatGPT plan for this request ({code or message[:160] or status}).")
    return ProviderError("chatgpt", status, f"{code} {param} {message}".strip())


def _error_parts(body: Any) -> tuple[str, str, str]:
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("code") or ""), str(error.get("message") or ""), str(error.get("param") or "")
    return "", str((body or {}).get("detail") or "") if isinstance(body, dict) else "", ""


async def _stream(payload: dict[str, Any], token: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return (output items, usage) of one completed response."""
    items: list[dict[str, Any]] = []
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
    async with _http().stream("POST", RESPONSES_URL, headers=headers, json=payload) as resp:
        if resp.status_code != 200:
            raw = (await resp.aread()).decode("utf-8", "replace")
            try:
                code, message, param = _error_parts(json.loads(raw))
            except ValueError:
                code, message, param = "", raw[:300], ""
            if resp.status_code == 401:
                raise _Unauthorized(code or message[:160])
            raise _failure(resp.status_code, code, message, param)
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:])
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "response.output_item.done":
                items.append(event.get("item") or {})
            elif kind == "response.completed":
                return items, (event.get("response") or {}).get("usage") or {}
            elif kind in ("response.failed", "response.incomplete", "error"):
                body = event.get("response") or event
                code, message, param = _error_parts(body)
                reason = str((body.get("incomplete_details") or {}).get("reason") or "")
                raise _failure(int(event.get("status") or 400), code or str(event.get("code") or ""),
                               message or reason or str(event.get("message") or kind), param)
    raise ProviderError("chatgpt", 503, "the answer stopped before it was complete")


class _Unauthorized(Exception):
    pass


async def generate(spec: ModelSpec, contents: Any, config: Any = None) -> Any:
    started = time.perf_counter()
    tools, wants_search = tools_from_config(config)
    system = system_text(config_value(config, "system_instruction")) or "You are Sylvan, a Windows desktop assistant."
    json_mode = str(config_value(config, "response_mime_type", "") or "").lower() == "application/json"
    if json_mode:
        system += _JSON_NOTE
    neutral = to_neutral(normalize_contents(contents))
    payload: dict[str, Any] = {"model": spec.model, "instructions": system, "input": build_input(neutral, tools),
                               "store": False, "stream": True}
    if wants_search:
        payload["tools"] = [{"type": "web_search"}]
    if effort := _effort(config):
        payload["reasoning"] = {"effort": effort}

    token = await asyncio.to_thread(chatgpt_auth.access_token)
    renewed = replayed = False
    while True:
        try:
            items, usage = await _stream(payload, token)
            break
        except _Unauthorized as exc:
            if renewed:
                raise PlanUnavailable("chatgpt", f"OpenAI did not accept the ChatGPT sign-in ({exc}). "
                                      "Sign in again in Settings, AI model.") from None
            renewed = True
            token = await asyncio.to_thread(chatgpt_auth.access_token, True, token)
        except ProviderError as exc:
            # Encrypted reasoning only works with the model and account that wrote it.
            if replayed or exc.status != 400 or not any(w in exc.body.lower() for w in ("encrypted", "reasoning")):
                raise
            replayed = True
            payload["input"] = build_input(neutral, tools, with_reasoning=False)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProviderError("chatgpt", 503, f"connection problem: {type(exc).__name__}") from exc

    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    reasoning: list[dict[str, Any]] = []
    sources: list[dict[str, str]] = []
    for item in items:
        if item.get("type") == "reasoning" and item.get("encrypted_content"):
            reasoning.append(item)
        elif item.get("type") == "function_call":
            calls.append({"id": item.get("call_id") or "", "name": item.get("name") or "",
                          "args": parse_tool_args(item.get("arguments"))})
        elif item.get("type") == "message":
            for block in item.get("content") or []:
                texts.append(str(block.get("text") or block.get("refusal") or ""))
                for note in block.get("annotations") or []:
                    if note.get("type") == "url_citation" and note.get("url") not in {s["url"] for s in sources}:
                        sources.append({"title": str(note.get("title") or ""), "url": str(note.get("url") or "")})
    if calls:  # even when empty: it also tells Gemini these calls are not its own
        calls[0]["extra"] = {REASONING_KEY: reasoning}
    text = "\n".join(t for t in texts if t)
    if json_mode:
        text = strip_json_fences(text)
    tokens_in, tokens_out = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    cached = int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0)
    elapsed_ms = (time.perf_counter() - started) * 1000
    usage_ledger.record("chatgpt", spec.model, {"input_tokens": max(0, tokens_in - cached), "output_tokens": tokens_out,
                                                "cache_read_input_tokens": cached}, 0.0, elapsed_ms)
    telemetry.record("model_call", provider="chatgpt", model=spec.model, ms=round(elapsed_ms, 1), tokens_in=tokens_in,
                     tokens_cached=cached, tokens_out=tokens_out, tool_calls=len(calls), ok=True)
    return build_response(text, calls, prompt_tokens=tokens_in, output_tokens=tokens_out, sources=sources or None,
                          model=str(spec))
