"""Multi-provider layer: spec parsing, genai <-> chat translation, adapters, Live emulation."""

from __future__ import annotations

import asyncio
import json

import httpx
import numpy as np
import pytest
from google.genai import types

from sylvan.providers import parse_model_spec, vendor_ready
from sylvan.providers import chat
from sylvan.providers.routing import RoutingClient
from sylvan.providers.translate import schema_to_json, to_neutral, tools_from_config
from sylvan.providers.turn_live import TurnLiveSession, _Endpointer


# ------------------------------------------------------------------ helpers


class _Recorder:
    """httpx MockTransport handler that replays queued JSON replies and records requests."""

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append({"url": str(request.url), "headers": dict(request.headers),
                              "json": json.loads(request.content or b"{}")})
        return httpx.Response(200, json=self.replies.pop(0))


@pytest.fixture
def mock_http(monkeypatch):
    def install(replies: list[dict]) -> _Recorder:
        rec = _Recorder(replies)
        client = httpx.AsyncClient(transport=httpx.MockTransport(rec))
        monkeypatch.setattr(chat, "_http", lambda: client)
        return rec

    return install


def _tool_config() -> types.GenerateContentConfig:
    return types.GenerateContentConfig(
        system_instruction="You are Sylvan.",
        temperature=0.1,
        tools=[types.Tool(function_declarations=[types.FunctionDeclaration(
            name="click_text",
            description="Click visible text",
            parameters=types.Schema(type=types.Type.OBJECT, properties={
                "text_query": types.Schema(type=types.Type.STRING, description="Label"),
                "index": types.Schema(type=types.Type.INTEGER),
            }, required=["text_query"]),
        )])],
    )


# ------------------------------------------------------------------ specs


@pytest.mark.parametrize("raw,vendor,model", [
    ("gemini-3.5-flash", "gemini", "gemini-3.5-flash"),
    ("models/gemini-x", "gemini", "models/gemini-x"),
    ("openai:gpt-5.1", "openai", "gpt-5.1"),
    ("claude:claude-sonnet-5-5", "anthropic", "claude-sonnet-5-5"),
    ("ollama:qwen2.5vl:7b", "ollama", "qwen2.5vl:7b"),
    ("openrouter:qwen/qwen3-vl-72b", "openrouter", "qwen/qwen3-vl-72b"),
    ("nonsense:thing", "gemini", "nonsense:thing"),
])
def test_parse_model_spec(raw, vendor, model):
    spec = parse_model_spec(raw)
    assert (spec.vendor, spec.model) == (vendor, model)


def test_vendor_ready_reads_env(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert vendor_ready("anthropic")[0] is False
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert vendor_ready("claude")[0] is True
    assert vendor_ready("ollama")[0] is True  # local, no key


def test_config_provider_fallback(monkeypatch):
    from sylvan.config import SylvanConfig

    monkeypatch.setenv("SYLVAN_PROVIDER", "openai:gpt-5.1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for name in ("SYLVAN_MODEL", "SYLVAN_AGENT_MODEL", "SYLVAN_REASONING_MODEL", "SYLVAN_ESCALATION_MODEL"):
        monkeypatch.delenv(name, raising=False)
    cfg = SylvanConfig(api_key="", api_keys=(), proxy_url="")
    assert cfg.model_id == "openai:gpt-5.1"
    assert cfg.agent_model_id == "openai:gpt-5.1"
    assert cfg.has_auth() is True
    router = cfg.build_genai_client()
    assert router.resolve("gemini-3.5-flash-lite").vendor == "openai"  # hardcoded Gemini names follow

    monkeypatch.delenv("OPENAI_API_KEY")
    assert SylvanConfig(api_key="", api_keys=(), proxy_url="").has_auth() is False


# ------------------------------------------------------------------ translation


def test_schema_to_json_lowercases_and_recurses():
    schema = types.Schema(type=types.Type.OBJECT, properties={
        "keys": types.Schema(type=types.Type.ARRAY, items=types.Schema(type=types.Type.STRING)),
        "mode": types.Schema(type=types.Type.STRING, enum=["a", "b"]),
    }, required=["keys"])
    out = schema_to_json(schema)
    assert out == {"type": "object", "properties": {
        "keys": {"type": "array", "items": {"type": "string"}},
        "mode": {"type": "string", "enum": ["a", "b"]},
    }, "required": ["keys"]}


def test_real_sylvan_tool_declarations_translate():
    from sylvan.live.client import _build_tool_declarations

    tools, wants_search = tools_from_config(types.GenerateContentConfig(tools=_build_tool_declarations()))
    assert not wants_search
    assert len(tools) >= 50
    for tool in tools:
        assert tool["parameters"]["type"] == "object"
        json.dumps(tool)  # everything is JSON-serializable


def test_function_responses_without_ids_match_calls_in_order():
    history = [
        types.Content(role="user", parts=[types.Part.from_text(text="go")]),
        types.Content(role="model", parts=[
            types.Part(function_call=types.FunctionCall(name="a", args={"x": 1})),
            types.Part(function_call=types.FunctionCall(name="b", args={})),
        ]),
        types.Content(role="user", parts=[
            types.Part.from_function_response(name="a", response={"result": "A"}),
            types.Part.from_function_response(name="b", response={"result": "B"}),
        ]),
        types.Content(role="user", parts=[types.Part.from_bytes(data=b"\xff\xd8jpg", mime_type="image/jpeg")]),
    ]
    msgs = to_neutral(history)
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "tool", "user"]
    call_ids = [c["id"] for c in msgs[1]["tool_calls"]]
    assert [msgs[2]["tool_call_id"], msgs[3]["tool_call_id"]] == call_ids
    assert msgs[4]["content"][0]["type"] == "image"
    # Translating again keeps the same ids (the model Content was updated in place).
    assert [c["id"] for c in to_neutral(history)[1]["tool_calls"]] == call_ids


def test_dangling_call_gets_a_placeholder_result():
    msgs = to_neutral([
        types.Content(role="user", parts=[types.Part.from_text(text="go")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(id="c1", name="a", args={}))]),
        types.Content(role="user", parts=[types.Part.from_text(text="never mind")]),
    ])
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "user"]


# ------------------------------------------------------------------ adapters


async def test_openai_adapter_round_trip(mock_http, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    rec = mock_http([{
        "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "click_text", "arguments": '{"text_query": "OK"}'}}
        ]}}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 9},
    }])
    contents = [types.Content(role="user", parts=[
        types.Part.from_text(text="press ok"),
        types.Part.from_bytes(data=b"\xff\xd8img", mime_type="image/jpeg"),
    ])]
    resp = await chat.generate(parse_model_spec("openai:gpt-5.1"), contents, _tool_config())

    sent = rec.requests[0]
    assert sent["url"] == "https://api.openai.com/v1/chat/completions"
    assert sent["headers"]["authorization"] == "Bearer sk-test"
    body = sent["json"]
    assert body["messages"][0] == {"role": "system", "content": "You are Sylvan."}
    assert body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert body["tools"][0]["function"]["parameters"]["properties"]["index"] == {"type": "integer"}
    assert resp.function_calls[0].name == "click_text"
    assert resp.function_calls[0].args == {"text_query": "OK"}
    assert resp.usage_metadata.prompt_token_count == 120


async def test_openai_adapter_drops_rejected_temperature(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if "temperature" in body:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: 'temperature'"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(chat, "_http", lambda: client)
    resp = await chat.generate(parse_model_spec("openai:o-model"), "hello",
                               types.GenerateContentConfig(temperature=0.2))
    assert resp.text == "hi"
    assert "temperature" not in calls[-1]


async def test_anthropic_adapter_orders_tool_results(mock_http, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    rec = mock_http([{"content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
                      "usage": {"input_tokens": 50, "output_tokens": 2}}])
    history = [
        types.Content(role="user", parts=[types.Part.from_text(text="click ok")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
            id="toolu_1", name="click_text", args={"text_query": "OK"}))]),
        types.Content(role="user", parts=[types.Part.from_function_response(name="click_text", response={"result": "ok"})]),
        types.Content(role="user", parts=[types.Part.from_bytes(data=b"\xff\xd8img", mime_type="image/jpeg")]),
    ]
    resp = await chat.generate(parse_model_spec("anthropic:claude-sonnet-5-5"), history, _tool_config())
    body = rec.requests[0]["json"]
    assert rec.requests[0]["headers"]["x-api-key"] == "sk-ant"
    assert body["system"] == "You are Sylvan."
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["user", "assistant", "user"]  # strictly alternating
    last = body["messages"][2]["content"]
    assert last[0]["type"] == "tool_result" and last[0]["tool_use_id"] == "toolu_1"
    assert last[1]["type"] == "image"
    assert body["tools"][0]["input_schema"]["required"] == ["text_query"]
    assert resp.text == "Done."


async def test_web_search_runs_as_internal_tool_loop(mock_http, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    async def fake_search(query, limit=6):
        assert query == "ryzen 9 price"
        return [{"title": "Shop", "url": "https://shop.example/r9", "snippet": "$399"}]

    monkeypatch.setattr(chat, "search_web", fake_search)
    rec = mock_http([
        {"choices": [{"message": {"content": "", "tool_calls": [{"id": "s1", "type": "function", "function": {
            "name": "search_web", "arguments": '{"query": "ryzen 9 price"}'}}]}}]},
        {"choices": [{"message": {"content": "It costs $399 (shop.example)."}, "finish_reason": "stop"}]},
    ])
    cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
    resp = await chat.generate(parse_model_spec("openai:gpt-5.1"), "price of ryzen 9", cfg)
    assert "399" in resp.text
    chunks = resp.candidates[0].grounding_metadata.grounding_chunks
    assert chunks[0].web.uri == "https://shop.example/r9"
    assert rec.requests[1]["json"]["messages"][-1]["role"] == "tool"
    assert not resp.function_calls


async def test_json_mode_strips_fences(mock_http, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk")
    mock_http([{"choices": [{"message": {"content": '```json\n{"found": true}\n```'}}]}])
    resp = await chat.generate(parse_model_spec("groq:llama-4"), "find it",
                               types.GenerateContentConfig(response_mime_type="application/json"))
    assert json.loads(resp.text) == {"found": True}


def test_ddg_parser_unwraps_redirects():
    from sylvan.providers.search import parse_ddg_html

    page = ('<div class="result results_links results_links_deep web-result">'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&rut=x">Ex <b>A</b></a>'
            '<a class="result__snippet" href="#">Snippet &amp; more</a></div>')
    assert parse_ddg_html(page, 5) == [{"title": "Ex A", "url": "https://example.com/a", "snippet": "Snippet & more"}]


# ------------------------------------------------------------------ routing + Live emulation


async def test_routing_client_sends_gemini_names_to_gemini():
    seen = {}

    class FakeModels:
        async def generate_content(self, model, contents, config=None):
            seen["model"] = model
            return "gemini-response"

    class FakeGemini:
        class aio:
            models = FakeModels()

    router = RoutingClient(gemini_factory=lambda: FakeGemini(), gemini_ready=True)
    assert await router.aio.models.generate_content(model="gemini-3.5-flash", contents="hi") == "gemini-response"
    assert seen["model"] == "gemini-3.5-flash"


async def test_turn_live_session_text_tool_and_reply_cycle():
    replies = [
        types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=[
            types.Part(function_call=types.FunctionCall(id="c1", name="scroll", args={"clicks": -5}))]))]),
        types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(role="model", parts=[
            types.Part(text="Scrolled down.")]))]),
    ]
    seen_histories = []

    async def fake_generate(model, history, cfg):
        seen_histories.append(list(history))
        return replies.pop(0)

    session = TurnLiveSession("openai:x", types.LiveConnectConfig(response_modalities=["AUDIO"]), fake_generate)
    await session.send_realtime_input(video=types.Blob(data=b"\xff\xd8frame", mime_type="image/jpeg"))
    await session.send_client_content(turns=types.Content(role="user", parts=[types.Part.from_text(text="scroll down")]))

    got = []
    async for msg in session.receive():
        got.append(msg)
        if msg.tool_call:
            fc = msg.tool_call.function_calls[0]
            await session.send_tool_response(function_responses=[
                types.FunctionResponse(name=fc.name, id=fc.id, response={"result": {"status": "ok"}})])
    assert got[0].tool_call.function_calls[0].name == "scroll"
    assert got[1].server_content.output_transcription.text == "Scrolled down."
    assert got[2].server_content.turn_complete
    # The first request carried the screen frame after the user's words.
    first = seen_histories[0]
    assert first[0].parts[0].text == "scroll down"
    assert first[1].parts[1].inline_data.data == b"\xff\xd8frame"


async def test_turn_live_session_voice_goes_through_stt_and_instant_handler():
    class FakeSTT:
        label = "fake"

        async def transcribe(self, pcm, rate=16000, language=""):
            return "next tab"

    async def never(*_a):
        raise AssertionError("model must not be called for an instant command")

    session = TurnLiveSession("openai:x", types.LiveConnectConfig(), never, stt=FakeSTT())
    handled = []

    async def instant(text):
        handled.append(text)
        return True

    session.instant_handler = instant
    loud = (np.ones(512, dtype=np.int16) * 3000).tobytes()
    quiet = np.zeros(512, dtype=np.int16).tobytes()
    for chunk in [loud] * 15 + [quiet] * 30:
        await session.send_realtime_input(audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000"))
    msgs = []
    async for msg in session.receive():
        msgs.append(msg)
    assert msgs[0].server_content.input_transcription.text == "next tab"
    assert msgs[-1].server_content.turn_complete
    assert handled == ["next tab"]


def test_endpointer_ignores_short_noise():
    vad = _Endpointer()
    click = (np.ones(160, dtype=np.int16) * 4000).tobytes()  # 10 ms pop
    quiet = np.zeros(512, dtype=np.int16).tobytes()
    assert vad.feed(click) is None
    assert all(vad.feed(quiet) is None for _ in range(40))


async def test_generate_records_timings(mock_http, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    path = tmp_path / "t.jsonl"
    monkeypatch.setenv("SYLVAN_TIMINGS_PATH", str(path))
    monkeypatch.setenv("SYLVAN_TIMINGS", "true")  # may be off in the environment running the tests
    mock_http([{"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}])
    await chat.generate(parse_model_spec("openai:gpt-5.1"), "hi")
    row = json.loads(path.read_text().splitlines()[-1])
    assert row["event"] == "model_call" and row["provider"] == "openai" and row["tokens_in"] == 3
    from sylvan.telemetry import summarize

    assert "model_call:gpt-5.1" in summarize(path)


async def test_tool_call_extras_are_echoed_back(mock_http, monkeypatch):
    """Servers that attach opaque data to tool calls (thought signatures) need it back verbatim."""
    monkeypatch.setenv("SYLVAN_COMPAT_BASE_URL", "http://compat.test/v1")
    monkeypatch.setenv("SYLVAN_COMPAT_API_KEY", "k")
    extra = {"extra_content": {"google": {"thought_signature": "sig=="}}}
    rec = mock_http([
        {"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "click_text", "arguments": "{}"}, **extra}]}}]},
        {"choices": [{"message": {"content": "done"}}]},
    ])
    spec = parse_model_spec("compat:m")
    hist = [types.Content(role="user", parts=[types.Part.from_text(text="go")])]
    r1 = await chat.generate(spec, hist, _tool_config())
    hist.append(r1.candidates[0].content)
    hist.append(types.Content(role="user", parts=[types.Part.from_function_response(name="click_text", response={})]))
    await chat.generate(spec, hist, _tool_config())
    echoed = rec.requests[1]["json"]["messages"][2]["tool_calls"][0]
    assert echoed["extra_content"] == extra["extra_content"]
    assert echoed["id"] == "c1"


def test_save_env_values_updates_in_place(tmp_path, monkeypatch):
    from sylvan.config import save_env_values

    env = tmp_path / ".env"
    env.write_text("# my keys\nGEMINI_API_KEY=abc\nSYLVAN_DRY_RUN=false\n", encoding="utf-8")
    monkeypatch.delenv("SYLVAN_PROVIDER", raising=False)
    save_env_values({"SYLVAN_DRY_RUN": "true", "SYLVAN_PROVIDER": "openai:gpt-6-luna"}, env)
    assert env.read_text(encoding="utf-8") == (
        "# my keys\nGEMINI_API_KEY=abc\nSYLVAN_DRY_RUN=true\nSYLVAN_PROVIDER=openai:gpt-6-luna\n"
    )
    import os

    assert os.environ["SYLVAN_PROVIDER"] == "openai:gpt-6-luna"
    save_env_values({"SYLVAN_PROVIDER": ""}, env)
    assert "SYLVAN_PROVIDER" not in os.environ


async def test_turn_live_model_errors_reach_on_notice():
    async def broken(*_a):
        raise RuntimeError("openai HTTP 401: bad key")

    session = TurnLiveSession("openai:x", types.LiveConnectConfig(), broken)
    notices = []
    session.on_notice = notices.append
    await session.send_client_content(turns=types.Content(role="user", parts=[types.Part.from_text(text="hi")]))
    msgs = [m async for m in session.receive()]
    assert msgs[-1].server_content.turn_complete
    assert notices and "401" in notices[0]


def test_placeholder_gemini_keys_do_not_count(monkeypatch):
    from sylvan.config import _load_api_keys

    monkeypatch.setenv("GEMINI_API_KEY", "your_api_key_here")
    monkeypatch.setenv("GEMINI_API_KEYS", "key1,key2,key3")
    assert _load_api_keys() == ()
