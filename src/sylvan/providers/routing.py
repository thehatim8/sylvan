"""A drop-in for ``google.genai.Client`` that routes each call by model spec.

``client.aio.models.generate_content(model="anthropic:claude-...")`` goes to Anthropic,
``model="gemini-3.5-flash"`` to Gemini, and so on. When Gemini has no key, bare Gemini model
names (defaults, or names hardcoded in a tool) go to the fallback provider instead.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from sylvan import telemetry
from sylvan.net import is_transient_error
from sylvan.providers import PLAN_VENDORS, ModelSpec, PlanUnavailable, parse_model_spec
from sylvan.providers.translate import _EXTRA_TAG, normalize_contents

_LOG = logging.getLogger("sylvan.live")

# Gemini models that take over while a plan (ChatGPT, Claude) can't be used.
BACKUP_FAST = "gemini-3.5-flash-lite"
BACKUP_SMART = "gemini-3.5-flash"
PLAN_RETRY_S = 300.0  # how long a plan that said no is left alone
_plan_off: dict[str, tuple[float, str]] = {}  # vendor -> (until, reason); shared, because clients are rebuilt often
# Told once each time a plan stops working: (vendor, reason). The app shows it to the user.
on_plan_unavailable: Optional[Callable[[str, str], None]] = None


def reset_plan_state(vendor: str = "") -> None:
    """Try the plan again at once (after signing in, or choosing it in Settings)."""
    _plan_off.pop(vendor, None) if vendor else _plan_off.clear()


def _mark_off(exc: PlanUnavailable) -> None:
    _plan_off[exc.vendor] = (time.monotonic() + PLAN_RETRY_S, str(exc))
    _LOG.warning("PLAN_UNAVAILABLE: %s: %s; using Gemini for now", exc.vendor, str(exc)[:200])
    if on_plan_unavailable is not None:
        try:
            on_plan_unavailable(exc.vendor, str(exc))
        except Exception:  # noqa: BLE001 - a notice must never break the task
            pass


def _signed(resp: Any, spec: ModelSpec) -> Any:
    """Note on the answer which model really gave it: a stand-in may have been used."""
    try:
        resp.model_version = str(spec)
    except Exception:  # noqa: BLE001 - only for display
        pass
    return resp


def _wants_deep_thought(config: Any) -> bool:
    level = getattr(getattr(config, "thinking_config", None), "thinking_level", None)
    return str(getattr(level, "value", level) or "").upper() == "HIGH"


def for_gemini(contents: Any) -> Any:
    """History another provider wrote, made acceptable to Gemini, which rejects tool calls it did not sign."""
    if not isinstance(contents, list) or not any(
        bytes(p.thought_signature or b"").startswith(_EXTRA_TAG)
        for c in contents for p in (getattr(c, "parts", None) or [])
    ):
        return contents
    out = []
    for content in normalize_contents(contents):
        parts = []
        for part in content.parts or []:
            if bytes(part.thought_signature or b"").startswith(_EXTRA_TAG):
                # Google's documented value for calls that did not come from Gemini.
                part = part.model_copy(update={"thought_signature": b"skip_thought_signature_validator"})
            parts.append(part)
        out.append(content.model_copy(update={"parts": parts}))
    return out


class _Models:
    def __init__(self, router: "RoutingClient") -> None:
        self._router = router

    async def generate_content(self, *, model: str, contents: Any, config: Any = None, **kwargs: Any) -> Any:
        spec = self._router.resolve(model)
        if spec.vendor in PLAN_VENDORS and self._router.gemini_ready:
            until, _why = _plan_off.get(spec.vendor, (0.0, ""))
            if time.monotonic() >= until:
                from sylvan.providers.chat import generate

                try:
                    return _signed(await generate(spec, contents, config), spec)
                except PlanUnavailable as exc:
                    _mark_off(exc)
                except Exception as exc:  # noqa: BLE001
                    if is_transient_error(exc) or getattr(exc, "vendor", "") != spec.vendor:
                        raise  # busy or a dropped connection: the caller retries
                    # The plan refused this request (model name, request shape ...): asking again would not help.
                    _mark_off(PlanUnavailable(spec.vendor, f"It refused the request: {str(exc)[:220]}"))
            spec = ModelSpec("gemini", BACKUP_SMART if _wants_deep_thought(config) else BACKUP_FAST)
        if spec.is_gemini:
            contents = for_gemini(contents)
            started = time.perf_counter()
            resp = None
            try:
                resp = await self._router.gemini.aio.models.generate_content(
                    model=spec.model, contents=contents, config=config, **kwargs
                )
                return _signed(resp, spec)
            finally:
                usage = getattr(resp, "usage_metadata", None)
                telemetry.record(
                    "model_call", provider="gemini", model=spec.model,
                    ms=round((time.perf_counter() - started) * 1000, 1),
                    tokens_in=int(getattr(usage, "prompt_token_count", 0) or 0),
                    tokens_cached=int(getattr(usage, "cached_content_token_count", 0) or 0),
                    tokens_out=int(getattr(usage, "candidates_token_count", 0) or 0),
                    ok=resp is not None,
                )
        from sylvan.providers.chat import generate

        return _signed(await generate(spec, contents, config), spec)


class _Live:
    def __init__(self, router: "RoutingClient") -> None:
        self._router = router

    def connect(self, *, model: str, config: Any = None) -> Any:
        spec = self._router.resolve(model)
        if spec.is_gemini:
            return self._router.gemini.aio.live.connect(model=spec.model, config=config)
        from sylvan.providers.chat import generate
        from sylvan.providers.turn_live import TurnLiveConnect

        async def _gen(_model: str, history: Any, cfg: Any) -> Any:
            return await generate(spec, history, cfg)

        return TurnLiveConnect(str(spec), config, _gen)


class _Aio:
    def __init__(self, router: "RoutingClient") -> None:
        self.models = _Models(router)
        self.live = _Live(router)
        self._router = router

    def __getattr__(self, name: str) -> Any:
        return getattr(self._router.gemini.aio, name)


class RoutingClient:
    def __init__(
        self,
        gemini_factory: Callable[[], Any],
        gemini_ready: bool,
        fallback: Optional[ModelSpec] = None,
    ) -> None:
        self._gemini_factory = gemini_factory
        self._gemini: Any = None
        self.gemini_ready = gemini_ready
        self.fallback = fallback
        self.aio = _Aio(self)

    @property
    def gemini(self) -> Any:
        if self._gemini is None:
            self._gemini = self._gemini_factory()
        return self._gemini

    def resolve(self, model: str) -> ModelSpec:
        spec = parse_model_spec(model)
        if spec.is_gemini and not self.gemini_ready and self.fallback is not None:
            return self.fallback
        return spec

    def __getattr__(self, name: str) -> Any:
        # Anything else (files, caches, _api_client ...) belongs to the Gemini client.
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.gemini, name)
