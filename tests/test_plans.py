"""ChatGPT plan sign-in and requests, falling back to Gemini, and switching providers in Settings.

A broken plan used to fail the whole task ("claude-code provider: Failed to authenticate"), and Settings kept the previous
provider's model name, saving claude-code:google/gemma-4-31b-it:free.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from google.genai import types

from sylvan.config import SylvanConfig, provider_role_updates
from sylvan.providers import PlanUnavailable, chatgpt, chatgpt_auth, parse_model_spec, routing, vendor_ready
from sylvan.providers.chat import ProviderError, generate
from sylvan.providers.routing import RoutingClient

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ALL_SCOPES = chatgpt_auth.SCOPES


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _int(n: int) -> str:
    return _b64(n.to_bytes((n.bit_length() + 7) // 8, "big"))


JWKS = {"keys": [{"kid": "k1", "kty": "RSA", "n": _int(KEY.public_key().public_numbers().n), "e": _int(65537)}]}


def _id_token(nonce: str, aud: str = "oaiapp_1", sub: str = "user-1", key=KEY, **over) -> str:
    claims = {"iss": chatgpt_auth.ISSUER, "aud": aud, "sub": sub, "email": "me@example.com", "nonce": nonce,
              "exp": time.time() + 600, **over}
    body = f'{_b64(json.dumps({"alg": "RS256", "kid": "k1"}).encode())}.{_b64(json.dumps(claims).encode())}'
    return f"{body}.{_b64(key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256()))}"


class FakeOpenAI:
    """Browser + token endpoint + model list."""

    def __init__(self, monkeypatch):
        self.posts: list[dict[str, str]] = []
        self.authorize: list[dict[str, str]] = []
        self.scope, self.callback, self.id_over = ALL_SCOPES, {}, {}
        self.refresh_reply = lambda n: httpx.Response(200, json={
            "access_token": f"access-r{n}", "refresh_token": f"refresh-r{n}", "expires_in": 3600})
        self.refreshes = self.refuse_codes = 0
        monkeypatch.setattr(chatgpt_auth, "_http_client",
                            lambda: httpx.Client(transport=httpx.MockTransport(self.handle)))

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == chatgpt_auth.JWKS_URL:
            return httpx.Response(200, json=JWKS)
        if url.endswith("/v1/models"):
            return httpx.Response(200, json={"models": [{"slug": "gpt-6.1-terra", "visibility": "list"},
                                                        {"slug": "secret", "visibility": "hide"}]})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.posts.append(form)
        if form.get("grant_type") == "refresh_token":
            self.refreshes += 1
            return self.refresh_reply(self.refreshes)
        if url == chatgpt_auth.REVOKE_URL:
            return httpx.Response(200)
        if self.refuse_codes:
            self.refuse_codes -= 1
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "code expired"})
        nonce = self.authorize[-1]["nonce"]
        return httpx.Response(200, json={
            "access_token": "access-1", "refresh_token": "refresh-1", "expires_in": 3600, "scope": self.scope,
            "id_token": _id_token(nonce, **self.id_over)})

    def browser(self, url: str) -> None:
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.authorize.append(query)
        reply = {"code": "c1", "state": query["state"], "client_id": "oaiapp_1", **self.callback}

        def _visit() -> None:
            try:
                forged = query["redirect_uri"] + "?code=evil&state=wrong&client_id=x"
                urllib.request.urlopen(forged, timeout=5)
            except urllib.error.HTTPError as exc:
                assert exc.code == 400
            urllib.request.urlopen(query["redirect_uri"] + "?" + "&".join(f"{k}={v}" for k, v in reply.items() if v), timeout=5)

        threading.Thread(target=_visit, daemon=True).start()


@pytest.fixture
def openai(monkeypatch, tmp_path):
    monkeypatch.setenv("SYLVAN_CHATGPT_STORE", str(tmp_path / "chatgpt.json"))
    monkeypatch.setattr(chatgpt_auth, "PREFERRED_PORT", 0)
    routing.reset_plan_state()
    yield FakeOpenAI(monkeypatch)
    routing.reset_plan_state()


# ---------------------------------------------------------------- sign in


def test_first_sign_in_registers_sylvan_and_the_next_one_reuses_it(openai):
    assert not vendor_ready("codex")[0]
    done = chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)
    assert done == {"email": "me@example.com", "models": ["gpt-6.1-terra"]} and vendor_ready("chatgpt")[0]
    first = openai.authorize[0]
    assert first["client_id"] == "dynamic_agent_client" and first["agent_name_hint"] == "Sylvan"
    assert first["redirect_uri"].startswith("http://127.0.0.1:") and first["redirect_uri"].endswith("/auth/callback")
    assert first["ext_agent_host_id"].startswith("urn:uuid:") and first["code_challenge_method"] == "S256"
    assert openai.posts[0]["client_id"] == "oaiapp_1" and openai.posts[0]["code"] == "c1"  # not the forged "evil"

    assert chatgpt_auth.sign_out() is True and not chatgpt_auth.signed_in()
    assert "refresh-1" not in chatgpt_auth.store_path().read_text()
    openai.callback = {"client_id": ""}
    chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)
    again = openai.authorize[1]
    assert again["client_id"] == "oaiapp_1" and "agent_name_hint" not in again
    assert again["ext_agent_host_id"] == first["ext_agent_host_id"]


@pytest.mark.parametrize("callback, id_over, says", [
    ({"error": "access_denied", "code": ""}, {}, "declined"),
    ({"client_id": ""}, {}, "registering"),
    ({"iss": "https://evil.example"}, {}, "did not come from OpenAI"),
    ({}, {"aud": "someone-else"}, "not meant for this sign-in"),
    ({}, {"nonce_over": True}, "not meant for this sign-in"),
    ({}, {"exp": 1}, "not meant for this sign-in"),
    ({}, {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)}, "could not be verified"),
])
def test_a_bad_sign_in_saves_nothing(openai, monkeypatch, callback, id_over, says):
    if id_over.pop("nonce_over", None):
        monkeypatch.setitem(globals(), "_id_token", lambda nonce, _real=_id_token, **k: _real("other", **k))
    openai.callback, openai.id_over = callback, id_over
    with pytest.raises(chatgpt_auth.SignInError, match=says):
        chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)
    assert not chatgpt_auth.signed_in() and "access_token" not in chatgpt_auth.load()


def test_sign_in_without_plan_permission_is_not_usable(openai):
    openai.scope = "openid email profile"
    with pytest.raises(chatgpt_auth.SignInError, match="not allowed to use your ChatGPT plan"):
        chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)
    assert not chatgpt_auth.signed_in()
    openai.scope = ALL_SCOPES
    routing._plan_off["chatgpt"] = (time.monotonic() + 99, "signed out")
    chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)  # asks again instead of silently reusing the "no"
    assert openai.authorize[1]["prompt"] == "consent" and "id_token_hint" not in openai.authorize[1]
    assert "prompt" not in openai.authorize[0] and chatgpt_auth.signed_in() and not routing._plan_off


def test_a_refused_code_starts_again_with_the_same_registration(openai):
    openai.refuse_codes = 1
    assert chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)["email"] == "me@example.com"
    first, second = openai.authorize
    assert first["client_id"] == "dynamic_agent_client" and second["client_id"] == "oaiapp_1"
    assert first["code_challenge"] != second["code_challenge"] and "prompt" not in second

    openai.refuse_codes = 9
    with pytest.raises(chatgpt_auth.SignInError, match="code expired"):
        chatgpt_auth.sign_in(open_browser=openai.browser, timeout_s=10)
    assert len(openai.authorize) == 4  # two tries, then it stops opening the browser


def test_an_idle_browser_connection_does_not_hold_up_the_reply(openai):
    import socket

    spare: list = []

    def _browser(url):
        port = urlsplit(parse_qs(urlsplit(url).query)["redirect_uri"][0]).port
        spare.append(socket.create_connection(("127.0.0.1", port)))
        openai.browser(url)

    started = time.monotonic()
    chatgpt_auth.sign_in(open_browser=_browser, timeout_s=10)
    assert time.monotonic() - started < 4
    spare[0].close()


def test_sign_in_can_be_cancelled(openai):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(chatgpt_auth.SignInError, match="cancelled"):
        chatgpt_auth.sign_in(open_browser=lambda url: None, timeout_s=10, cancel=cancel)


# ---------------------------------------------------------------- renewing


def _store(**over):
    chatgpt_auth._save({"client_id": "oaiapp_1", "refresh_token": "refresh-1", "access_token": "access-1",
                        "scopes": ALL_SCOPES.split(), "expires_at": time.time() + 3600, "host_id": "urn:uuid:x", **over})


def test_an_expired_token_is_renewed_once_even_when_many_ask(openai):
    _store(expires_at=time.time() - 5)
    got: list[str] = []
    threads = [threading.Thread(target=lambda: got.append(chatgpt_auth.access_token())) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert got == ["access-r1"] * 6 and openai.refreshes == 1
    assert chatgpt_auth.load()["refresh_token"] == "refresh-r1"


def test_a_dead_refresh_token_asks_for_sign_in_but_a_server_error_does_not(openai):
    _store(expires_at=0)
    openai.refresh_reply = lambda n: httpx.Response(503, text="busy")
    with pytest.raises(RuntimeError, match="503"):
        chatgpt_auth.access_token()
    assert chatgpt_auth.signed_in()
    openai.refresh_reply = lambda n: httpx.Response(400, json={"error": {"code": "refresh_token_reused"}})
    with pytest.raises(PlanUnavailable, match="Continue with ChatGPT"):
        chatgpt_auth.access_token()
    assert not chatgpt_auth.signed_in() and chatgpt_auth.load()["client_id"] == "oaiapp_1"


# ---------------------------------------------------------------- requests


def _sse(*events) -> httpx.Response:
    return httpx.Response(200, text="".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events))


def _done(**usage):
    return {"type": "response.completed", "response": {"usage": usage}}


def _item(**item):
    return {"type": "response.output_item.done", "item": item}


@pytest.fixture
def api(openai, monkeypatch):
    """Scripted answers for POST /v1/responses; returns (requests, answers)."""
    _store()
    sent: list[dict] = []
    answers: list = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append({"auth": request.headers["authorization"], **json.loads(request.content)})
        return answers.pop(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handle))
    monkeypatch.setattr(chatgpt, "_http", lambda: client)
    return SimpleNamespace(sent=sent, answers=answers, openai=openai)


SPEC = parse_model_spec("codex:gpt-6.1-terra")


def _config(level=None):
    decl = types.FunctionDeclaration(name="scroll", description="Scroll", parameters=types.Schema(
        type="OBJECT", properties={"clicks": types.Schema(type="INTEGER")}, required=["clicks"]))
    return types.GenerateContentConfig(
        system_instruction="be brief", tools=[types.Tool(function_declarations=[decl])], temperature=0.1,
        max_output_tokens=50, thinking_config=types.ThinkingConfig(thinking_level=level) if level else None)


async def test_a_tool_step_round_trips_with_reasoning_and_screenshot(api):
    thought = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "abc"}
    api.answers += [
        _sse(_item(**thought), _item(type="function_call", call_id="call_9", name="scroll", arguments='{"clicks": -3}'),
             _done(input_tokens=100, output_tokens=7, input_tokens_details={"cached_tokens": 60})),
        _sse(_item(type="message", content=[{"type": "output_text", "text": "Done."}]), _done(input_tokens=5, output_tokens=1)),
    ]
    history = [types.Content(role="user", parts=[types.Part(text="scroll down")])]
    first = await generate(SPEC, history, _config(types.ThinkingLevel.HIGH))
    assert first.function_calls[0].args == {"clicks": -3} and first.usage_metadata.prompt_token_count == 100
    history += [first.candidates[0].content, types.Content(role="user", parts=[
        types.Part(function_response=types.FunctionResponse(name="scroll", response={"result": "ok"})),
        types.Part.from_bytes(data=b"jpg", mime_type="image/jpeg")])]
    second = await generate(SPEC, history, _config())
    assert second.text == "Done."

    one, two = api.sent
    assert one["auth"] == "Bearer access-1" and one["store"] is False and one["stream"] is True
    assert one["reasoning"] == {"effort": "high"} and "reasoning" not in two
    assert not {"temperature", "max_output_tokens", "tools", "previous_response_id"} & set(one)
    assert one["input"][0]["type"] == "additional_tools" and one["input"][0]["tools"][0]["name"] == "scroll"
    kinds = [i["type"] for i in two["input"]]
    assert kinds == ["additional_tools", "message", "reasoning", "function_call", "function_call_output", "message"]
    assert two["input"][2] == thought and two["input"][3]["call_id"] == two["input"][4]["call_id"] == "call_9"
    assert two["input"][5]["content"][0]["image_url"].startswith("data:image/jpeg;base64,")


async def test_web_search_uses_the_plan_and_returns_sources(api):
    api.answers.append(_sse(_item(type="message", content=[{"type": "output_text", "text": "$15", "annotations": [
        {"type": "url_citation", "url": "https://shop.example/x", "title": "X"}]}]), _done()))
    resp = await generate(SPEC, "price of X", types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]))
    assert api.sent[0]["tools"] == [{"type": "web_search"}]
    assert resp.candidates[0].grounding_metadata.grounding_chunks[0].web.uri == "https://shop.example/x"


async def test_a_rejected_token_is_renewed_once_then_reported(api):
    api.answers += [httpx.Response(401, json={"detail": "no"}), _sse(_done()), *[httpx.Response(401, json={"detail": "no"})] * 2]
    await generate(SPEC, "hi", None)
    assert [s["auth"] for s in api.sent] == ["Bearer access-1", "Bearer access-r1"]
    with pytest.raises(PlanUnavailable, match="did not accept"):
        await generate(SPEC, "hi", None)


async def test_errors_are_sorted_into_plan_problem_retry_and_bug(api):
    from sylvan.net import is_transient_error

    limit = {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}
    api.answers += [httpx.Response(429, json={"error": limit}),
                    _sse({"type": "response.failed", "response": {"error": limit}}),
                    httpx.Response(403, json={"detail": "region"})]
    for _ in range(3):
        with pytest.raises(PlanUnavailable):
            await generate(SPEC, "hi", None)
    api.answers += [httpx.Response(503, json={"detail": "busy"}),
                    _sse(_item(type="message", content=[{"type": "output_text", "text": "half an ans"}]))]
    for _ in range(2):  # the second stream ends without response.completed
        with pytest.raises(ProviderError) as err:
            await generate(SPEC, "hi", None)
        assert is_transient_error(err.value)
    api.answers.append(httpx.Response(400, json={"error": {"code": "subscription_sharing_unsupported_capability", "param": "tools"}}))
    with pytest.raises(ProviderError, match="tools"):
        await generate(SPEC, "hi", None)


# ---------------------------------------------------------------- Gemini takes over


def _router(seen):
    async def _gemini(model, contents, config=None):
        seen.append((model, contents))
        return "gemini answer"

    fake = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gemini)))
    return RoutingClient(gemini_factory=lambda: fake, gemini_ready=True)


async def test_gemini_takes_over_when_the_plan_runs_out_and_the_user_is_told_once(api, monkeypatch):
    told, seen = [], []
    monkeypatch.setattr(routing, "on_plan_unavailable", lambda vendor, why: told.append((vendor, why)))
    api.answers += [
        _sse(_item(type="function_call", call_id="c", name="scroll", arguments="{}"), _done()),
        httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}}),
    ]
    models = _router(seen).aio.models
    first = await models.generate_content(model="chatgpt:gpt-6.1-terra", contents="go", config=_config())
    history = [types.Content(role="user", parts=[types.Part(text="go")]), first.candidates[0].content]
    for level in (None, types.ThinkingLevel.HIGH):
        assert await models.generate_content(model="chatgpt:gpt-6.1-terra", contents=history, config=_config(level)) == "gemini answer"
    assert [m for m, _ in seen] == [routing.BACKUP_FAST, routing.BACKUP_SMART]
    assert len(api.sent) == 2 and len(told) == 1 and "used up" in told[0][1]  # the plan is left alone for a while
    assert seen[0][1][1].parts[0].thought_signature == b"skip_thought_signature_validator"


@pytest.mark.parametrize("status", [400, 404])
async def test_a_request_the_plan_refuses_goes_to_gemini_but_a_busy_plan_is_retried(api, monkeypatch, status):
    told, seen = [], []
    monkeypatch.setattr(routing, "on_plan_unavailable", lambda vendor, why: told.append(why))
    models = _router(seen).aio.models
    api.answers.append(httpx.Response(503, json={"detail": "busy"}))
    with pytest.raises(ProviderError):
        await models.generate_content(model="chatgpt:m", contents="hi")
    api.answers.append(httpx.Response(status, json={"error": {"code": "model_not_found", "param": "model"}}))
    for _ in range(2):
        assert await models.generate_content(model="chatgpt:m", contents="hi") == "gemini answer"
    assert len(told) == 1 and "model_not_found" in told[0] and len(api.sent) == 2


async def test_a_signed_out_claude_plan_no_longer_fails_the_task(openai, monkeypatch):
    seen: list = []
    monkeypatch.setattr("sylvan.providers.cli.claude_cli_path", lambda: None)
    assert await _router(seen).aio.models.generate_content(model="claude-code:sonnet", contents="hi") == "gemini answer"


def test_gemini_is_a_backup_only_for_plans(monkeypatch):
    def _cfg(agent, live="gemini-4-live"):
        return SylvanConfig(api_key="k", api_keys=("k",), model_id=live, agent_model_id=agent)

    assert _cfg("chatgpt:gpt-6.1-terra").backup_model() == routing.BACKUP_FAST
    assert _cfg("ollama:qwen2.5vl:7b").backup_model() == ""  # chosen so nothing leaves the PC
    assert _cfg("chatgpt:gpt-6.1-terra", live="ollama:x").backup_model() == ""


async def test_a_slow_plan_model_is_backed_up_by_gemini(openai):
    from sylvan.agent.executor import TaskOrchestrator
    from sylvan.safety import SafetyPolicy
    from sylvan.windows.actions import WindowsActions

    async def _gen(model, contents, config):
        if model.startswith("chatgpt"):
            await asyncio.sleep(30)
        return model

    cfg = SylvanConfig(api_key="k", api_keys=("k",), model_id="gemini-4-live", agent_model_id="chatgpt:m",
                       agent_escalation_model_id="chatgpt:m")
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    orch = TaskOrchestrator(config=cfg, safety=SafetyPolicy(), actions=WindowsActions(safety=SafetyPolicy(), config=cfg),
                            genai_client_getter=lambda: client)
    orch.SLOW_CALL_S, orch.SLOW_PLAN_CALL_S = 0.01, 0.05
    assert await asyncio.wait_for(orch._generate_step([]), 5) == routing.BACKUP_FAST


# ---------------------------------------------------------------- Settings


@pytest.fixture
def dialog(openai, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from sylvan.ui.hud import SettingsDialog

    app = QApplication.instance() or QApplication([])

    def _open(current):
        dlg = SettingsDialog(current_voice="Puck", current_thinking="DYNAMIC", current_watch=False, current_watch_interval=3.0,
                             current_corner="top-right", on_preview_voice=lambda *a: None, current_provider=current)
        dlg._app = app
        return dlg

    return _open


def _choose(dlg, vendor):
    dlg._provider_combo.setCurrentIndex(dlg._provider_combo.findData(vendor))
    return dlg.selected_provider()


def test_switching_provider_never_keeps_the_old_model_name(dialog):
    dlg = dialog("openrouter:google/gemma-4-31b-it:free")
    assert dlg.selected_provider()["changed"] == ""
    assert _choose(dlg, "claude-code")["spec"] == "claude-code:sonnet"
    _store(models=["gpt-6.2-sol", "gpt-6.1-terra"], email="me@example.com")
    picked = _choose(dlg, "chatgpt")
    assert picked["spec"] == "chatgpt:gpt-6.1-terra" and picked["agent_only"] == "1"
    assert "Using ChatGPT plan: me@example.com" in dlg._chatgpt_status.text() and dlg._key_row.isHidden()
    assert not dlg._chatgpt_card.isHidden() and dlg._google_card.isHidden()


def test_switching_to_a_plan_and_back_to_gemini_leaves_nothing_behind(dialog):
    updates = provider_role_updates(_choose(dialog(""), "chatgpt"))
    assert updates["SYLVAN_AGENT_MODEL"] == updates["SYLVAN_REASONING_MODEL"] == "chatgpt:gpt-6.1-terra"
    assert updates["SYLVAN_PROVIDER"] == ""  # Gemini stays the voice
    back = provider_role_updates(_choose(dialog("chatgpt:gpt-6.1-terra"), "gemini"))
    assert set(back.values()) == {""} and len(back) == 4
    assert provider_role_updates(dialog("chatgpt:gpt-6.1-terra").selected_provider()) == {}  # nothing touched


def test_gemini_keeps_the_voice_and_finding_things_on_screen(monkeypatch):
    for name in ("SYLVAN_AGENT_MODEL", "SYLVAN_REASONING_MODEL"):
        monkeypatch.setenv(name, "chatgpt:gpt-6.1-terra")
    cfg = SylvanConfig()
    assert cfg.agent_escalation_model_id == cfg.reasoning_model_id == "chatgpt:gpt-6.1-terra"
    assert cfg.model_id == "gemini-4-live" and cfg.grounding_model_id == "gemini-3.5-flash-lite"


async def test_the_second_try_at_finding_a_target_uses_the_same_model(monkeypatch):
    from sylvan.safety import SafetyPolicy
    from sylvan.windows import actions as mod

    asked: list[str] = []

    async def _locate(**kw):
        asked.append(kw["model_id"])
        return {"status": "error", "detail": "429 RESOURCE_EXHAUSTED"}

    monkeypatch.setattr(mod, "locate_visual_target", _locate)
    monkeypatch.setattr(mod, "grab_raw_screen", lambda: None)
    monkeypatch.setattr(mod, "get_primary_screen_rect", lambda: (0, 0, 10, 10))
    cfg = SylvanConfig(api_key="a", api_keys=("a", "b"), reasoning_model_id="chatgpt:m", grounding_model_id="finder")
    actions = mod.WindowsActions(safety=SafetyPolicy(), config=cfg)
    actions.genai_client = object()
    await actions.click_visual("the red button")
    assert asked == ["finder", "finder"]


async def test_the_doctor_checks_the_voice_model_with_a_live_connection(monkeypatch):
    from contextlib import asynccontextmanager

    from sylvan import cli

    opened: list[str] = []

    @asynccontextmanager
    async def _connect(model, config=None):
        opened.append(model)
        yield object()

    fake = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=_connect), models=None))
    router = RoutingClient(gemini_factory=lambda: fake, gemini_ready=True)
    monkeypatch.setattr(SylvanConfig, "build_genai_client", lambda self, *_a: router)
    ok, detail = await cli._ping("gemini-4-live", live=True)
    assert ok and "voice" in detail and opened == ["gemini-4-live"]


async def test_the_chat_responder_does_not_spend_the_plan_once_per_gemini_key(monkeypatch):
    from sylvan.agent.chat_responder import ChatResponder

    asked: list[str] = []

    async def _gen(model, contents, config):
        asked.append(model)
        if model.startswith("chatgpt"):
            raise TimeoutError
        return SimpleNamespace(text='{"reply": "hi"}')

    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gen)))
    cfg = SylvanConfig(api_key="a", api_keys=("a", "b", "c"), model_id="gemini-4-live", agent_model_id="chatgpt:m",
                       agent_escalation_model_id="chatgpt:m")
    me = SimpleNamespace(contact="Sam", app="WhatsApp", sent=[], answered=[], style="", _decide_fn=None, config=cfg,
                         actions=SimpleNamespace(genai_client=client))
    assert await ChatResponder._decide(me, b"jpg") == {"reply": "hi"}
    assert asked == ["chatgpt:m", routing.BACKUP_FAST]
