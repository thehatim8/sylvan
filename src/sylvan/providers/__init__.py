"""Model providers for Sylvan: Gemini plus any OpenAI-compatible or Anthropic model.

Every model setting (SYLVAN_MODEL, SYLVAN_AGENT_MODEL, ...) takes a ``vendor:model`` spec.
A bare name (``gemini-3.5-flash``) is a Gemini model, as before. Examples::

    openai:gpt-5.1                  anthropic:claude-sonnet-5-5
    openrouter:qwen/qwen3-vl-72b    ollama:qwen2.5vl:7b
    groq:llama-4-scout              compat:my-model   (SYLVAN_COMPAT_BASE_URL)

The rest of Sylvan keeps calling ``client.aio.models.generate_content`` and
``client.aio.live.connect``: :class:`sylvan.providers.routing.RoutingClient` sends each
call to the right backend and translates google-genai types both ways.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

# vendor -> (default base URL, env var holding the key, kind)
# kind: "gemini" (native google-genai), "openai" (Chat Completions wire format), "anthropic" (Messages API)
VENDORS: dict[str, tuple[str, str, str]] = {
    "gemini": ("", "GEMINI_API_KEY", "gemini"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "openai"),
    "anthropic": ("https://api.anthropic.com", "ANTHROPIC_API_KEY", "anthropic"),  # SDK convention: no /v1
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "openai"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "openai"),
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY", "openai"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY", "openai"),
    "together": ("https://api.together.xyz/v1", "TOGETHER_API_KEY", "openai"),
    "fireworks": ("https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY", "openai"),
    "azure": ("", "AZURE_OPENAI_API_KEY", "openai"),
    "ollama": ("http://127.0.0.1:11434/v1", "", "openai"),
    "lmstudio": ("http://127.0.0.1:1234/v1", "", "openai"),
    "vllm": ("http://127.0.0.1:8000/v1", "", "openai"),
    "compat": ("", "SYLVAN_COMPAT_API_KEY", "openai"),
    # Your own signed-in Claude Code CLI (Claude Pro/Max plan quota); see providers/cli.py.
    "claude-code": ("", "", "claude-cli"),
    # Your ChatGPT plan (the one Codex uses), through Sign in with ChatGPT; see providers/chatgpt_auth.py.
    "chatgpt": ("https://api.openai.com/v1", "", "chatgpt"),
}

ALIASES = {"google": "gemini", "claude": "anthropic", "lm-studio": "lmstudio", "custom": "compat",
           "claude-cli": "claude-code", "claude-subscription": "claude-code",
           "codex": "chatgpt", "chatgpt-plan": "chatgpt"}

# Vendors paid for by a personal plan: they can run out or be signed out in the middle of the day.
PLAN_VENDORS = frozenset({"claude-code", "chatgpt"})


class PlanUnavailable(RuntimeError):
    """A plan can't be used right now (signed out, limit reached, not allowed). The message is written for the user."""

    def __init__(self, vendor: str, message: str) -> None:
        self.vendor = vendor
        super().__init__(message)

# Vendors that run on this machine and need no key.
LOCAL_VENDORS = frozenset({"ollama", "lmstudio", "vllm"})


@dataclass(frozen=True)
class ModelSpec:
    """A parsed ``vendor:model`` string."""

    vendor: str
    model: str

    @property
    def kind(self) -> str:
        return VENDORS.get(self.vendor, ("", "", "openai"))[2]

    @property
    def is_gemini(self) -> bool:
        return self.kind == "gemini"

    def __str__(self) -> str:
        return self.model if self.is_gemini else f"{self.vendor}:{self.model}"


def parse_model_spec(raw: str) -> ModelSpec:
    """Split ``vendor:model``; a bare or unknown-prefixed name is a Gemini model id.

    Only the first colon separates the vendor, so ``ollama:qwen2.5vl:7b`` keeps its tag.
    """
    text = (raw or "").strip()
    if text.startswith("models/"):
        return ModelSpec("gemini", text)
    if ":" in text:
        head, tail = text.split(":", 1)
        vendor = ALIASES.get(head.strip().lower(), head.strip().lower())
        if vendor in VENDORS and tail.strip():
            return ModelSpec(vendor, tail.strip())
    return ModelSpec("gemini", text)


VENDOR_NAMES = {"gemini": "Gemini", "anthropic": "Claude", "claude-code": "Claude plan", "chatgpt": "ChatGPT plan",
                "openai": "OpenAI", "openrouter": "OpenRouter", "xai": "xAI", "groq": "Groq", "deepseek": "DeepSeek",
                "ollama": "Ollama", "lmstudio": "LM Studio", "vllm": "vLLM"}


def vendor_name(vendor: str) -> str:
    return VENDOR_NAMES.get(vendor, vendor.replace("-", " ").title())


def model_label(raw: str) -> str:
    """A model spec as shown to the user: "Gemini 3.5 Flash Lite", "sonnet (Claude plan)"."""
    spec = parse_model_spec(raw)
    if spec.is_gemini:
        name = spec.model.removeprefix("models/")
        return " ".join(w if w[:1].isdigit() else w.capitalize() for w in name.split("-"))
    return f"{spec.model} ({vendor_name(spec.vendor)})"


def vendor_base_url(vendor: str) -> str:
    """Base URL for a vendor: ``<VENDOR>_BASE_URL`` overrides the default."""
    env_name = "SYLVAN_COMPAT_BASE_URL" if vendor == "compat" else f"{vendor.upper()}_BASE_URL"
    override = os.getenv(env_name, "").strip()
    if vendor == "azure" and not override:
        override = os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
    return (override or VENDORS.get(vendor, ("", "", ""))[0]).rstrip("/")


def vendor_api_key(vendor: str) -> str:
    env_name = VENDORS.get(vendor, ("", "", ""))[1]
    if not env_name:
        return ""
    value = os.getenv(env_name, "").strip()
    return "" if value in ("", "your_api_key_here") else value


def vendor_ready(vendor: str) -> tuple[bool, str]:
    """Return (usable, reason) for a vendor from the environment alone (no network)."""
    vendor = ALIASES.get(vendor, vendor)
    if vendor not in VENDORS:
        return False, f"unknown provider '{vendor}'"
    if vendor == "gemini":
        placeholders = {"", "your_api_key_here", "key1", "key2", "key3"}
        extra = [k.strip() for k in os.getenv("GEMINI_API_KEYS", "").replace("\n", ",").split(",")]
        has = bool(vendor_api_key("gemini") not in placeholders or any(k not in placeholders for k in extra)
                   or os.getenv("SYLVAN_PROXY_URL", "").strip())
        return has, "ok" if has else "GEMINI_API_KEY or SYLVAN_PROXY_URL is not set"
    if vendor in LOCAL_VENDORS:
        return True, f"local server at {vendor_base_url(vendor)}"
    if vendor == "claude-code":
        import shutil

        exe = os.getenv("SYLVAN_CLAUDE_CLI", "").strip() or shutil.which("claude")
        return (True, f"Claude Code CLI at {exe} (sign in with `claude auth login`)") if exe else (
            False, "the `claude` CLI is not installed (or set SYLVAN_CLAUDE_CLI)")
    if vendor == "chatgpt":
        from sylvan.providers import chatgpt_auth

        return (True, "signed in with ChatGPT") if chatgpt_auth.signed_in() else (
            False, "not signed in: Settings > AI model > Continue with ChatGPT, or `python -m sylvan login chatgpt`")
    if vendor in ("compat", "azure") and not vendor_base_url(vendor):
        hint = "SYLVAN_COMPAT_BASE_URL" if vendor == "compat" else "AZURE_OPENAI_ENDPOINT"
        return False, f"{hint} is not set"
    if not vendor_api_key(vendor):
        return False, f"{VENDORS[vendor][1]} is not set"
    return True, "ok"


def default_provider() -> Optional[ModelSpec]:
    """The SYLVAN_PROVIDER spec, used for every model role not set explicitly."""
    raw = os.getenv("SYLVAN_PROVIDER", "").strip()
    return parse_model_spec(raw) if raw else None


__all__ = [
    "ALIASES",
    "LOCAL_VENDORS",
    "ModelSpec",
    "PLAN_VENDORS",
    "PlanUnavailable",
    "VENDORS",
    "default_provider",
    "parse_model_spec",
    "vendor_api_key",
    "vendor_base_url",
    "vendor_ready",
]
