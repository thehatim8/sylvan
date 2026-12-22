"""HTTP adapters: OpenAI-compatible Chat Completions and the Anthropic Messages API.

No vendor SDKs: each adapter is a thin httpx client that takes genai-style requests and
returns a genai ``GenerateContentResponse``, so callers cannot tell the backend apart.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import time
from typing import Any, Optional

import httpx

from sylvan import telemetry
from sylvan.providers import ModelSpec, vendor_api_key, vendor_base_url
from sylvan.providers.search import format_results_for_prompt, search_web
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

_LOG = logging.getLogger("sylvan.providers")
_RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
_SEARCH_TOOL = {
    "name": "search_web",
    "description": "Search the web. Returns titles, URLs and snippets of current results.",
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "Search engine query"}},
        "required": ["query"],
    },
}
_JSON_NOTE = "\n\nRespond with a single valid JSON object only: no prose, no markdown fences."


class ProviderError(RuntimeError):
    """An HTTP error from a provider; str() keeps the status code so quota checks still work."""

    def __init__(self, vendor: str, status: int, body: str) -> None:
        self.vendor = vendor
        self.status = status
        self.body = body
        super().__init__(f"{vendor} HTTP {status}: {body[:500]}")


_HTTP: Optional[httpx.AsyncClient] = None
_HTTP_LOOP: Any = None


def _http() -> httpx.AsyncClient:
    """One pooled client per event loop (tests and the MCP server run their own loops)."""
    global _HTTP, _HTTP_LOOP
    loop = asyncio.get_running_loop()
    if _HTTP is None or _HTTP_LOOP is not loop or _HTTP.is_closed:
        _HTTP = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
        _HTTP_LOOP = loop
    return _HTTP


async def post_json(vendor: str, url: str, headers: dict[str, str], payload: dict[str, Any],
                    attempts: int = 3) -> dict[str, Any]:
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            resp = await _http().post(url, headers=headers, json=payload)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last = exc
            await asyncio.sleep(0.6 * (2 ** attempt))
            continue
        if resp.status_code < 300:
            return resp.json()
        err = ProviderError(vendor, resp.status_code, resp.text)
        if resp.status_code not in _RETRY_STATUS or attempt == attempts - 1:
            raise err
        last = err
        retry_after = resp.headers.get("retry-after", "")
        delay = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else 0.8 * (2 ** attempt)
        await asyncio.sleep(min(delay, 8.0) + random.random() * 0.2)
    raise last or RuntimeError(f"{vendor}: request failed")


def _drop_param_for_error(payload: dict[str, Any], err: ProviderError) -> bool:
    """Retry-once helper: drop a parameter this model rejects (e.g. temperature on reasoning models)."""
    if err.status != 400:
        return False
    body = err.body.lower()
    for key in ("temperature", "max_completion_tokens", "max_tokens", "top_p", "parallel_tool_calls"):
        if key in payload and key in body:
            payload.pop(key)
            return True
    return False


# ---------------------------------------------------------------- OpenAI-compatible


def _openai_messages(system: str, neutral: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for msg in neutral:
        if msg["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": msg["tool_call_id"],
                        "content": "".join(b.get("text", "") for b in msg["content"])})
        elif msg["role"] == "assistant":
            text = "\n".join(b["text"] for b in msg["content"] if b["type"] == "text")
            item: dict[str, Any] = {"role": "assistant", "content": text or None}
            if msg.get("tool_calls"):
                item["tool_calls"] = [
                    {**{k: v for k, v in (c.get("extra") or {}).items() if not k.startswith("_")}, "id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)}}
                    for c in msg["tool_calls"]
                ]
            out.append(item)
        else:
            blocks: list[dict[str, Any]] = []
            for b in msg["content"]:
                if b["type"] == "text":
                    blocks.append({"type": "text", "text": b["text"]})
                elif b["type"] == "image":
                    blocks.append({"type": "image_url", "image_url": {"url": image_data_url(b)}})
            if all(b["type"] == "text" for b in blocks):
                out.append({"role": "user", "content": "\n".join(b["text"] for b in blocks)})
            else:
                out.append({"role": "user", "content": blocks})
    return out


async def _openai_call(spec: ModelSpec, system: str, neutral: list[dict[str, Any]],
                       tools: list[dict[str, Any]], config: Any) -> dict[str, Any]:
    base = vendor_base_url(spec.vendor)
    key = vendor_api_key(spec.vendor)
    headers = {"Content-Type": "application/json"}
    if spec.vendor == "azure":
        headers["api-key"] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    if spec.vendor == "openrouter":
        headers["HTTP-Referer"] = "https://github.com/sylvan-assistant"
        headers["X-Title"] = "Sylvan"
    payload: dict[str, Any] = {"model": spec.model, "messages": _openai_messages(system, neutral)}
    if tools:
        payload["tools"] = [{"type": "function", "function": t} for t in tools]
    temperature = config_value(config, "temperature")
    if temperature is not None:
        payload["temperature"] = float(temperature)
    max_out = config_value(config, "max_output_tokens")
    if max_out:
        payload["max_completion_tokens" if spec.vendor == "openai" else "max_tokens"] = int(max_out)
    url = f"{base}/chat/completions"
    try:
        return await post_json(spec.vendor, url, headers, payload)
    except ProviderError as err:
        if _drop_param_for_error(payload, err):
            return await post_json(spec.vendor, url, headers, payload)
        raise


def _openai_result(data: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str, int, int]:
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    if isinstance(content, list):  # some gateways return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        call = {"id": tc.get("id") or "", "name": fn.get("name", ""), "args": parse_tool_args(fn.get("arguments"))}
        extra = {k: v for k, v in tc.items() if k not in ("id", "type", "function", "index")}
        if extra:
            call["extra"] = extra  # echoed back verbatim next turn (e.g. thought signatures)
        calls.append(call)
    finish = {"length": "MAX_TOKENS", "content_filter": "SAFETY"}.get(choice.get("finish_reason") or "", "STOP")
    usage = data.get("usage") or {}
    return content, calls, finish, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


# ---------------------------------------------------------------- Anthropic


def _anthropic_messages(neutral: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            merged = out[-1]["content"] + blocks
            # tool_result blocks must lead a user message
            merged.sort(key=lambda b: 0 if b.get("type") == "tool_result" else 1)
            out[-1]["content"] = merged
        else:
            out.append({"role": role, "content": blocks})

    for msg in neutral:
        if msg["role"] == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": msg["tool_call_id"],
                           "content": "".join(b.get("text", "") for b in msg["content"]) or "{}"}])
        elif msg["role"] == "assistant":
            blocks = [{"type": "text", "text": b["text"]} for b in msg["content"] if b["type"] == "text" and b["text"].strip()]
            for c in msg.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"] or {}})
            push("assistant", blocks)
        else:
            blocks = []
            for b in msg["content"]:
                if b["type"] == "text" and b["text"].strip():
                    blocks.append({"type": "text", "text": b["text"]})
                elif b["type"] == "image":
                    blocks.append({"type": "image", "source": {
                        "type": "base64", "media_type": b["mime"],
                        "data": base64.b64encode(b["data"]).decode("ascii")}})
            push("user", blocks)
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(start)"}]})
    return out


async def _anthropic_call(spec: ModelSpec, system: str, neutral: list[dict[str, Any]],
                          tools: list[dict[str, Any]], config: Any) -> dict[str, Any]:
    headers = {
        "x-api-key": vendor_api_key("anthropic"),
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": spec.model,
        "max_tokens": int(config_value(config, "max_output_tokens") or 4096),
        "messages": _anthropic_messages(neutral),
    }
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                            for t in tools]
    temperature = config_value(config, "temperature")
    if temperature is not None:
        payload["temperature"] = max(0.0, min(1.0, float(temperature)))
    base = vendor_base_url("anthropic")
    url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    try:
        return await post_json("anthropic", url, headers, payload)
    except ProviderError as err:
        if _drop_param_for_error(payload, err):
            return await post_json("anthropic", url, headers, payload)
        raise


def _anthropic_result(data: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str, int, int]:
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in data.get("content") or []:
        if block.get("type") == "text":
            texts.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            calls.append({"id": block.get("id", ""), "name": block.get("name", ""), "args": block.get("input") or {}})
    finish = {"max_tokens": "MAX_TOKENS", "refusal": "SAFETY"}.get(data.get("stop_reason") or "", "STOP")
    usage = data.get("usage") or {}
    return ("\n".join(t for t in texts if t), calls, finish,
            int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0))


# ---------------------------------------------------------------- entry point


async def generate(spec: ModelSpec, contents: Any, config: Any = None) -> Any:
    """genai-compatible generate_content for a non-Gemini model spec."""
    if spec.kind == "claude-cli":
        from sylvan.providers import cli

        return await cli.generate(spec, contents, config)
    if spec.kind == "chatgpt":
        from sylvan.providers import chatgpt

        return await chatgpt.generate(spec, contents, config)
    started = time.perf_counter()
    history = normalize_contents(contents)
    system = system_text(config_value(config, "system_instruction"))
    json_mode = str(config_value(config, "response_mime_type", "") or "").lower() == "application/json"
    if json_mode:
        system = (system + _JSON_NOTE) if system else _JSON_NOTE.strip()
    tools, wants_search = tools_from_config(config)
    if wants_search:
        tools = tools + [_SEARCH_TOOL]
        system += ("\n\nUse search_web for anything current (prices, news, versions, docs). "
                   "Search before answering; cite the URLs you used.")
    neutral = to_neutral(history)
    call = _anthropic_call if spec.kind == "anthropic" else _openai_call
    parse = _anthropic_result if spec.kind == "anthropic" else _openai_result

    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    total_in = total_out = 0
    # Web search runs as an internal tool loop; every other tool call goes back to the caller.
    for _round in range(4):
        data = await call(spec, system, neutral, tools, config)
        text, calls, finish, tok_in, tok_out = parse(data)
        total_in += tok_in
        total_out += tok_out
        search_calls = [c for c in calls if c["name"] == _SEARCH_TOOL["name"]]
        if not search_calls or not wants_search:
            break
        other_calls = [c for c in calls if c["name"] != _SEARCH_TOOL["name"]]
        if other_calls:
            calls = other_calls
            break
        neutral.append({"role": "assistant", "content": [{"type": "text", "text": text}] if text else [],
                        "tool_calls": search_calls})
        for sc in search_calls:
            query = str(sc["args"].get("query") or "")
            try:
                rows = await search_web(query, limit=6)
                result = format_results_for_prompt(rows) if rows else "No results."
                for row in rows:
                    if row["url"] not in seen_urls:
                        seen_urls.add(row["url"])
                        sources.append({"title": row["title"], "url": row["url"]})
            except Exception as exc:  # noqa: BLE001 - tell the model, let it answer from knowledge
                result = f"Search failed: {exc}"
            neutral.append({"role": "tool", "tool_call_id": sc["id"], "name": sc["name"],
                            "content": [{"type": "text", "text": result}]})
    else:
        calls = [c for c in calls if c["name"] != _SEARCH_TOOL["name"]]

    if json_mode:
        text = strip_json_fences(text)
    telemetry.record(
        "model_call", provider=spec.vendor, model=spec.model, ms=round((time.perf_counter() - started) * 1000, 1),
        tokens_in=total_in, tokens_out=total_out, tool_calls=len(calls),
    )
    return build_response(text, calls, finish_reason=finish, prompt_tokens=total_in, output_tokens=total_out,
                          sources=sources or None, model=str(spec))
