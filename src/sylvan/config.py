"""Configuration loader for Sylvan."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[2]
)
load_dotenv(PROJECT_ROOT / ".env")
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    load_dotenv(Path(getattr(sys, "_MEIPASS")) / ".env", override=False)


def _load_api_keys() -> tuple[str, ...]:
    """Load one or more Gemini API keys from GEMINI_API_KEY and GEMINI_API_KEYS."""
    raw_items: list[str] = []
    primary = os.getenv("GEMINI_API_KEY", "").strip()
    if primary:
        raw_items.append(primary)
    extra = os.getenv("GEMINI_API_KEYS", "")
    for chunk in extra.replace("\n", ",").split(","):
        val = chunk.strip()
        if val:
            raw_items.append(val)
    seen: set[str] = set()
    keys: list[str] = []
    for item in raw_items:
        if item == "your_api_key_here" or item in seen:
            continue
        seen.add(item)
        keys.append(item)
    return tuple(keys)

AVAILABLE_VOICES: tuple[tuple[str, str], ...] = (
    ("Puck", "Upbeat & energetic"),
    ("Charon", "Informative & steady"),
    ("Kore", "Firm & clear"),
    ("Fenrir", "Dynamic & expressive"),
    ("Aoede", "Breezy & smooth"),
    ("Leda", "Warm & youthful"),
    ("Orus", "Calm & grounded"),
    ("Zephyr", "Bright & crisp"),
)


@dataclass(frozen=True)
class SylvanConfig:
    """Runtime settings for Sylvan, loaded from environment with safe defaults."""

    api_keys: tuple[str, ...] = field(default_factory=_load_api_keys)
    api_key: str = field(
        default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip() or ((_load_api_keys() or ("",))[0])
    )
    proxy_url: str = field(default_factory=lambda: os.getenv("SYLVAN_PROXY_URL", "").strip().rstrip("/"))
    proxy_token: str = field(default_factory=lambda: os.getenv("SYLVAN_PROXY_TOKEN", "").strip())
    model_id: str = field(default_factory=lambda: os.getenv("SYLVAN_MODEL", "gemini-4-live").strip())
    voice_name: str = field(default_factory=lambda: os.getenv("SYLVAN_VOICE", "Puck").strip())
    thinking_level: str = field(default_factory=lambda: os.getenv("SYLVAN_THINKING_LEVEL", "DYNAMIC").strip().upper())
    turbo_mode: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_TURBO", "true").strip().lower() != "false"
    )
    reasoning_model_id: str = field(default_factory=lambda: os.getenv("SYLVAN_REASONING_MODEL", "gemini-3.5-flash-lite").strip())

    # Audio settings (Gemini Live API standard PCM rates)
    audio_input_rate: int = 16000
    audio_output_rate: int = 24000
    audio_channels: int = 1
    audio_chunk_frames: int = 512

    # Screen capture settings (Free-Tier 65k TPM budget friendly)
    max_screen_width: int = 1280
    max_screen_height: int = 720
    jpeg_quality: int = 70
    watch_interval_seconds: float = field(
        default_factory=lambda: float(os.getenv("SYLVAN_WATCH_INTERVAL_SECONDS", "3.0"))
    )

    # Safety & UX
    toast_timeout_seconds: int = field(
        default_factory=lambda: int(os.getenv("SYLVAN_TOAST_TIMEOUT_SECONDS", "30"))
    )
    idle_timeout_seconds: int = 180
    privacy_blocklist: tuple[str, ...] = (
        "1password",
        "bitwarden",
        "keepass",
        "lastpass",
        "dashlane",
        "inprivate",
        "incognito",
        "windows security",
        "credential",
    )

    def has_auth(self) -> bool:
        """Return True if either a proxy URL or at least one Gemini API key is configured."""
        return bool(self.proxy_url or self.api_key or self.api_keys)

    def build_genai_client(self, api_key_override: str = ""):
        """Construct a google.genai.Client routed through SYLVAN_PROXY_URL or direct API key."""
        from google import genai

        if self.proxy_url and not api_key_override:
            headers = {"X-Sylvan-Token": self.proxy_token} if self.proxy_token else {}
            return genai.Client(
                api_key="sylvan-proxy",
                http_options={
                    "base_url": self.proxy_url,
                    "api_version": "v1beta",
                    "headers": headers,
                },
            )
        return genai.Client(
            api_key=api_key_override or self.api_key,
            http_options={"api_version": "v1beta"},
        )


def load_config() -> SylvanConfig:
    """Return a fresh SylvanConfig instance."""
    return SylvanConfig()
