"""Translate google-genai request/response types to a neutral chat format and back.

The neutral format is a list of messages::

    {"role": "user" | "assistant" | "tool",
     "content": [{"type": "text", "text": str} | {"type": "image", "mime": str, "data": bytes}],
     "tool_calls": [{"id": str, "name": str, "args": dict}],   # assistant only
     "tool_call_id": str, "name": str}                          # tool only

Adapters (OpenAI-compatible, Anthropic) turn this into their own wire format.
"""

from __future__ import annotations

import base64
import enum
import json
import re
import uuid
from typing import Any, Iterable, Optional

from google.genai import types

_IMAGE_MIMES = ("image/jpeg", "image/png", "image/webp", "image/gif")
# Provider-specific data attached to a tool call (e.g. a thought signature) that must be sent back
# verbatim on the next request. It travels inside Part.thought_signature, tagged with this prefix.
_EXTRA_TAG = b"sylvan-extra:"


def pack_extra(extra: dict[str, Any]) -> Optional[bytes]:
    return _EXTRA_TAG + json.dumps(extra, separators=(",", ":")).encode("utf-8") if extra else None


def unpack_extra(blob: Any) -> dict[str, Any]:
    if isinstance(blob, (bytes, bytearray)) and bytes(blob).startswith(_EXTRA_TAG):
        try:
            value = json.loads(bytes(blob)[len(_EXTRA_TAG):].decode("utf-8"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}
    return {}


# ---------------------------------------------------------------- request side


def _as_part(item: Any) -> Optional[types.Part]:
    if item is None:
        return None
    if isinstance(item, types.Part):
        return item
    if isinstance(item, str):
        return types.Part.from_text(text=item)
    if isinstance(item, types.Blob):
        return types.Part(inline_data=item)
    if isinstance(item, types.FunctionCall):
        return types.Part(function_call=item)
    if isinstance(item, types.FunctionResponse):
        return types.Part(function_response=item)
    if isinstance(item, dict):
        try:
            return types.Part.model_validate(item)
        except Exception:
            return types.Part.from_text(text=json.dumps(item, default=str))
    return types.Part.from_text(text=str(item))


def normalize_contents(contents: Any) -> list[types.Content]:
    """Accept every shape generate_content accepts and return a list of Content."""
    if contents is None:
        return []
    if isinstance(contents, types.Content):
        return [contents]
    if isinstance(contents, dict) and "parts" in contents:
        return [types.Content.model_validate(contents)]
    if not isinstance(contents, (list, tuple)):
        part = _as_part(contents)
        return [types.Content(role="user", parts=[part])] if part else []
    out: list[types.Content] = []
    loose: list[types.Part] = []
    for item in contents:
        if isinstance(item, types.Content) or (isinstance(item, dict) and "parts" in item):
            if loose:
                out.append(types.Content(role="user", parts=loose))
                loose = []
            out.append(item if isinstance(item, types.Content) else types.Content.model_validate(item))
        else:
            part = _as_part(item)
            if part is not None:
                loose.append(part)
    if loose:
        out.append(types.Content(role="user", parts=loose))
    return out


def system_text(system_instruction: Any) -> str:
    """Flatten a system_instruction (str, Part, Content or list) to plain text."""
    if not system_instruction:
        return ""
    if isinstance(system_instruction, str):
        return system_instruction
    chunks: list[str] = []
    for content in normalize_contents(system_instruction):
        for part in content.parts or []:
            if part.text:
                chunks.append(part.text)
    return "\n".join(chunks)


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "model_dump"):
        try:
            return _jsonable(value.model_dump(exclude_none=True))
        except Exception:
            pass
    return str(value)


def new_call_id() -> str:
    return "call_" + uuid.uuid4().hex[:20]


def to_neutral(contents: Iterable[types.Content]) -> list[dict[str, Any]]:
    """Convert genai history to neutral messages.

    Gemini function responses often carry no id: they are matched, by name and in order, to the
    calls of the latest assistant turn (ids are invented for calls that have none).
    """
    messages: list[dict[str, Any]] = []
    pending: list[tuple[str, str]] = []  # (id, name) of calls still waiting for a response
    for content in contents:
        role = (content.role or "user").lower()
        parts = list(content.parts or [])
        if role in ("model", "assistant"):
            text_chunks: list[str] = []
            calls: list[dict[str, Any]] = []
            for part in parts:
                if part.thought:
                    continue
                if part.text:
                    text_chunks.append(part.text)
                if part.function_call is not None:
                    fc = part.function_call
                    cid = fc.id or new_call_id()
                    if not fc.id:
                        try:
                            fc.id = cid  # keep the same id if this Content is translated again
                        except Exception:
                            pass
                    call = {"id": cid, "name": fc.name or "", "args": _jsonable(dict(fc.args or {}))}
                    extra = unpack_extra(part.thought_signature)
                    if extra:
                        call["extra"] = extra
                    calls.append(call)
            msg: dict[str, Any] = {"role": "assistant", "content": []}
            if text_chunks:
                msg["content"].append({"type": "text", "text": "\n".join(text_chunks)})
            if calls:
                msg["tool_calls"] = calls
                pending = [(c["id"], c["name"]) for c in calls]
            if msg["content"] or calls:
                messages.append(msg)
            continue

        user_blocks: list[dict[str, Any]] = []
        for part in parts:
            if part.function_response is not None:
                fr = part.function_response
                cid = fr.id or ""
                if not cid:
                    for i, (pid, pname) in enumerate(pending):
                        if pname == fr.name:
                            cid = pid
                            pending.pop(i)
                            break
                else:
                    pending = [p for p in pending if p[0] != cid]
                if not cid:
                    # No matching call (history was trimmed): keep the information as plain text.
                    user_blocks.append({"type": "text", "text": f"[Result of {fr.name}]: "
                                        + json.dumps(_jsonable(fr.response or {}), ensure_ascii=False)})
                    continue
                messages.append({
                    "role": "tool",
                    "tool_call_id": cid,
                    "name": fr.name or "",
                    "content": [{"type": "text",
                                 "text": json.dumps(_jsonable(fr.response or {}), ensure_ascii=False)}],
                })
            elif part.text:
                user_blocks.append({"type": "text", "text": part.text})
            elif part.inline_data is not None and part.inline_data.data:
                mime = (part.inline_data.mime_type or "").lower()
                if mime in _IMAGE_MIMES:
                    user_blocks.append({"type": "image", "mime": mime, "data": part.inline_data.data})
            elif part.function_call is not None:
                fc = part.function_call
                user_blocks.append({"type": "text", "text": f"[Called {fc.name}({json.dumps(_jsonable(dict(fc.args or {})))})]"})
        if user_blocks:
            messages.append({"role": "user", "content": user_blocks})
    # A call that never got a response would be rejected by every API: answer it.
    _close_dangling_calls(messages)
    return messages


def _close_dangling_calls(messages: list[dict[str, Any]]) -> None:
    answered = {m.get("tool_call_id") for m in messages if m["role"] == "tool"}
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg["role"] == "assistant" and msg.get("tool_calls"):
            missing = [c for c in msg["tool_calls"] if c["id"] not in answered]
            insert_at = i + 1
            while insert_at < len(messages) and messages[insert_at]["role"] == "tool":
                insert_at += 1
            for call in missing:
                messages.insert(insert_at, {
                    "role": "tool", "tool_call_id": call["id"], "name": call["name"],
                    "content": [{"type": "text", "text": '{"result": {"status": "skipped"}}'}],
                })
                insert_at += 1
        i += 1


def image_data_url(block: dict[str, Any]) -> str:
    return f"data:{block['mime']};base64,{base64.b64encode(block['data']).decode('ascii')}"


# ------------------------------------------------------------------ tools


def _enum_value(value: Any) -> Any:
    return value.value if isinstance(value, enum.Enum) else value


def schema_to_json(schema: Any) -> dict[str, Any]:
    """Convert a genai Schema (OpenAPI subset, upper-case types) to JSON Schema."""
    if schema is None:
        return {"type": "object", "properties": {}}
    if isinstance(schema, dict):
        data = schema
    elif hasattr(schema, "model_dump"):
        data = schema.model_dump(exclude_none=True)
    else:
        return {"type": "object", "properties": {}}
    out: dict[str, Any] = {}
    stype = _enum_value(data.get("type"))
    if stype:
        stype = str(stype).lower()
        if stype != "type_unspecified":
            out["type"] = stype
    if data.get("description"):
        out["description"] = data["description"]
    if data.get("enum"):
        out["enum"] = list(data["enum"])
    if data.get("format") and stype == "string" and data["format"] in ("date-time", "date", "email", "uri"):
        out["format"] = data["format"]
    if data.get("properties"):
        out["properties"] = {k: schema_to_json(v) for k, v in data["properties"].items()}
        if "type" not in out:
            out["type"] = "object"
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
    if data.get("required"):
        out["required"] = list(data["required"])
    if data.get("items") is not None:
        out["items"] = schema_to_json(data["items"])
    elif out.get("type") == "array":
        out["items"] = {}
    if data.get("any_of"):
        out["anyOf"] = [schema_to_json(s) for s in data["any_of"]]
    for key in ("minimum", "maximum", "min_items", "max_items"):
        if data.get(key) is not None:
            out[{"min_items": "minItems", "max_items": "maxItems"}.get(key, key)] = data[key]
    if data.get("nullable") and "type" in out:
        out["type"] = [out["type"], "null"]
    return out


def tools_from_config(config: Any) -> tuple[list[dict[str, Any]], bool]:
    """Return ([{name, description, parameters}], wants_web_search) from a genai config."""
    tools = getattr(config, "tools", None) if config is not None else None
    if isinstance(config, dict):
        tools = config.get("tools")
    out: list[dict[str, Any]] = []
    wants_search = False
    for tool in tools or []:
        if isinstance(tool, dict):
            try:
                tool = types.Tool.model_validate(tool)
            except Exception:
                continue
        if getattr(tool, "google_search", None) is not None or getattr(tool, "google_search_retrieval", None) is not None:
            wants_search = True
        for fd in getattr(tool, "function_declarations", None) or []:
            if fd.parameters_json_schema is not None:
                params = _jsonable(fd.parameters_json_schema)
            else:
                params = schema_to_json(fd.parameters)
            if not isinstance(params, dict) or params.get("type") != "object":
                params = {"type": "object", "properties": {}}
            out.append({"name": fd.name or "", "description": fd.description or "", "parameters": params})
    return out, wants_search


def config_value(config: Any, name: str, default: Any = None) -> Any:
    if config is None:
        return default
    if isinstance(config, dict):
        return config.get(name, default)
    value = getattr(config, name, None)
    return default if value is None else value


# -------------------------------------------------------------- response side


def strip_json_fences(text: str) -> str:
    """Models outside Gemini often wrap JSON in ```json fences; JSON mode callers want it bare."""
    m = re.match(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", text, re.DOTALL)
    return m.group(1) if m else text


def build_response(
    text: str,
    tool_calls: list[dict[str, Any]],
    *,
    finish_reason: str = "STOP",
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    sources: Optional[list[dict[str, str]]] = None,
    model: str = "",
) -> types.GenerateContentResponse:
    parts: list[types.Part] = []
    if text:
        parts.append(types.Part(text=text))
    for call in tool_calls:
        parts.append(types.Part(
            function_call=types.FunctionCall(id=call.get("id") or new_call_id(), name=call["name"], args=call.get("args") or {}),
            thought_signature=pack_extra(call.get("extra") or {}),
        ))
    grounding = None
    if sources:
        grounding = types.GroundingMetadata(grounding_chunks=[
            types.GroundingChunk(web=types.GroundingChunkWeb(uri=s.get("url", ""), title=s.get("title", "")))
            for s in sources
        ])
    reason = {"STOP": types.FinishReason.STOP, "MAX_TOKENS": types.FinishReason.MAX_TOKENS,
              "SAFETY": types.FinishReason.SAFETY}.get(finish_reason, types.FinishReason.OTHER)
    return types.GenerateContentResponse(
        candidates=[types.Candidate(
            content=types.Content(role="model", parts=parts),
            finish_reason=reason,
            grounding_metadata=grounding,
        )],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            total_token_count=prompt_tokens + output_tokens,
        ),
        model_version=model or None,
    )


def parse_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {"value": value}
    except Exception:
        # Some local models emit almost-JSON; keep what can be recovered.
        m = re.search(r"\{.*\}", str(raw), re.DOTALL)
        if m:
            try:
                value = json.loads(m.group(0))
                if isinstance(value, dict):
                    return value
            except Exception:
                pass
        return {}
