"""Use a Claude subscription through the official Claude Code CLI (``claude-code:<model>``).

Sylvan never reads or copies the CLI's login: it runs your own ``claude`` program, signed in with
your account, in headless mode (``claude -p``), with Claude Code's own tools turned off, and asks
for structured JSON that says which Sylvan tools to call. Usage counts against your plan's limits.
Anthropic's terms allow running the CLI yourself; they do not allow apps to offer Claude logins to
other people, so this is for your own machine only.

Each request starts a CLI process (about 2-4 s overhead), so it suits the agent / reasoning roles
better than the real-time voice role.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any, Optional

from sylvan import telemetry
from sylvan.providers import ModelSpec, PlanUnavailable
from sylvan.providers import usage as usage_ledger
from sylvan.providers.translate import (
    build_response,
    config_value,
    new_call_id,
    normalize_contents,
    strip_json_fences,
    system_text,
    to_neutral,
    tools_from_config,
)

_SESSION_MARKERS = frozenset({"CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_SESSION_ID"})
_MAX_IMAGES = 2
_MAX_RESULT_CHARS = 2500
_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string", "description": "Text for the user (empty if only calling tools)"},
        "tool_calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "args": {"type": "object"}},
                "required": ["name", "args"],
            },
        },
    },
    "required": ["reply", "tool_calls"],
}


def claude_cli_path() -> Optional[str]:
    return os.getenv("SYLVAN_CLAUDE_CLI", "").strip() or shutil.which("claude")


def _tools_block(tools: list[dict[str, Any]]) -> str:
    if not tools:
        return ""
    lines = ["\n\nTOOLS YOU CAN CALL (put them in tool_calls; args must match the parameters):"]
    for t in tools:
        lines.append(f"- {t['name']}: {t['description'][:400]}\n  parameters: {json.dumps(t['parameters'], separators=(',', ':'))}")
    lines.append("Call tools only when needed. When the task is done or you need the user, put your answer in "
                 "reply and leave tool_calls empty. You will get each tool's result in the next message.")
    return "\n".join(lines)


def _transcript(neutral: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten the conversation into one user message (the CLI takes user turns only)."""
    images_left = _MAX_IMAGES
    keep_image_ids: set[int] = set()
    for idx in range(len(neutral) - 1, -1, -1):
        if images_left and any(b["type"] == "image" for b in neutral[idx]["content"]):
            keep_image_ids.add(idx)
            images_left -= 1
    blocks: list[dict[str, Any]] = [{"type": "text", "text": "CONVERSATION SO FAR (newest last):"}]
    for idx, msg in enumerate(neutral[-40:], start=max(0, len(neutral) - 40)):
        role = msg["role"]
        if role == "assistant":
            text = " ".join(b["text"] for b in msg["content"] if b["type"] == "text")
            calls = "; ".join(f"{c['name']}({json.dumps(c['args'])[:300]})" for c in msg.get("tool_calls") or [])
            blocks.append({"type": "text", "text": f"[YOU] {text}" + (f" [CALLED] {calls}" if calls else "")})
        elif role == "tool":
            result = "".join(b.get("text", "") for b in msg["content"])[:_MAX_RESULT_CHARS]
            blocks.append({"type": "text", "text": f"[RESULT of {msg.get('name', '')}] {result}"})
        else:
            for b in msg["content"]:
                if b["type"] == "text":
                    blocks.append({"type": "text", "text": f"[USER] {b['text']}"})
                elif b["type"] == "image" and idx in keep_image_ids:
                    blocks.append({"type": "image", "source": {
                        "type": "base64", "media_type": b["mime"], "data": base64.b64encode(b["data"]).decode("ascii")}})
                elif b["type"] == "image":
                    blocks.append({"type": "text", "text": "[older screenshot omitted]"})
    blocks.append({"type": "text", "text": "Now give your next step as the JSON object."})
    return blocks


async def generate(spec: ModelSpec, contents: Any, config: Any = None) -> Any:
    exe = claude_cli_path()
    if not exe:
        raise PlanUnavailable("claude-code", "claude-code provider: the `claude` CLI was not found. Install Claude Code and run "
                           "`claude auth login`, or set SYLVAN_CLAUDE_CLI to its path.")
    usage_ledger.check_budget("claude-code")  # Sylvan's own caps, before spending any plan quota
    started = time.perf_counter()
    tools, wants_search = tools_from_config(config)
    system = system_text(config_value(config, "system_instruction")) or "You are Sylvan, a Windows desktop assistant."
    system += _tools_block(tools)
    json_mode = str(config_value(config, "response_mime_type", "") or "").lower() == "application/json"
    if json_mode:
        system += "\n\nPut the JSON the user asked for, as a string, in reply."
    neutral = to_neutral(normalize_contents(contents))
    message = {"type": "user", "message": {"role": "user", "content": _transcript(neutral)}}

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as fh:
        fh.write(system)
        system_file = fh.name
    args = [exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--no-session-persistence", "--model", spec.model or "sonnet",
            "--json-schema", json.dumps(_SCHEMA), "--system-prompt-file", system_file]
    # Web research uses Claude Code's own WebSearch tool; otherwise every built-in tool is off.
    args += ["--tools", "WebSearch"] if wants_search else ["--tools", ""]
    # Strip API-key variables so the CLI uses its own signed-in subscription, not a key from .env.
    # CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) is kept: it *is* the subscription login.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ANTHROPIC_", "CLAUDECODE")) and k not in _SESSION_MARKERS}
    try:
        # subprocess.run in a thread works on every event loop (qasync's included).
        proc = await asyncio.to_thread(
            subprocess.run, args, input=(json.dumps(message) + "\n").encode("utf-8"), capture_output=True,
            env=env, timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out, err = proc.stdout, proc.stderr
    finally:
        try:
            os.unlink(system_file)
        except OSError:
            pass

    result: dict[str, Any] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = event
    if not result:
        raise PlanUnavailable("claude-code", f"claude-code provider: no result (exit {proc.returncode}): {err.decode('utf-8', 'replace')[-300:]}")
    usage = result.get("usage") or {}
    elapsed_ms = (time.perf_counter() - started) * 1000
    if usage or not result.get("is_error"):
        usage_ledger.record("claude-code", spec.model, usage, float(result.get("total_cost_usd") or 0.0),
                            elapsed_ms, ok=not result.get("is_error"))
    if result.get("is_error"):
        raise PlanUnavailable("claude-code", f"claude-code provider: {str(result.get('result'))[:300]}")
    data = result.get("structured_output")
    if not isinstance(data, dict):
        try:
            data = json.loads(strip_json_fences(str(result.get("result") or "")))
        except ValueError:
            data = {"reply": str(result.get("result") or ""), "tool_calls": []}
    known = {t["name"] for t in tools}
    calls = [{"id": new_call_id(), "name": c.get("name", ""), "args": c.get("args") or {}}
             for c in data.get("tool_calls") or [] if isinstance(c, dict) and c.get("name") in known]
    if calls:
        calls[0]["extra"] = {"_from": "claude-code"}  # tells Gemini, if it takes over, that these calls are not its own
    reply = str(data.get("reply") or "")
    if json_mode:
        reply = strip_json_fences(reply)
    telemetry.record("model_call", provider="claude-code", model=spec.model,
                     ms=round(elapsed_ms, 1),
                     tokens_in=int(usage.get("input_tokens") or 0), tokens_out=int(usage.get("output_tokens") or 0),
                     tool_calls=len(calls))
    return build_response(reply, calls, prompt_tokens=int(usage.get("input_tokens") or 0),
                          output_tokens=int(usage.get("output_tokens") or 0), model=str(spec))
