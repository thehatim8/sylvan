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


def _role_model(env_name: str, gemini_default: str) -> str:
    """A model role: its own env var, else SYLVAN_PROVIDER, else the Gemini default."""
    explicit = os.getenv(env_name, "").strip() if env_name else ""
    return explicit or os.getenv("SYLVAN_PROVIDER", "").strip() or gemini_default


def _grounding_default() -> str:
    """Finding a point on a screenshot: the reasoning model, except on a plan, where Gemini keeps this job.

    The prompt and coordinate scale are tuned for Gemini, and it runs on many clicks, which would eat into the plan.
    """
    from sylvan.providers import PLAN_VENDORS, parse_model_spec

    model = _role_model("SYLVAN_REASONING_MODEL", "gemini-3.5-flash-lite")
    return "gemini-3.5-flash-lite" if parse_model_spec(model).vendor in PLAN_VENDORS else model


def parse_language_codes(raw: str) -> tuple[str, ...]:
    """'en-US, ur-PK' -> ('en-US', 'ur-PK'). Blank, 'auto' or junk entries are dropped."""
    import re

    out: list[str] = []
    for part in re.split(r"[,;\s]+", str(raw or "")):
        code = part.strip()
        if not code or code.lower() == "auto":
            continue
        if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", code) and code not in out:
            out.append(code)
    return tuple(out)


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
        if item in ("your_api_key_here", "key1", "key2", "key3") or item in seen:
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
    # Model roles take "vendor:model" specs (openai:..., anthropic:..., ollama:...); a bare name is Gemini.
    # SYLVAN_PROVIDER fills every role that is not set explicitly.
    model_id: str = field(default_factory=lambda: _role_model("SYLVAN_MODEL", "gemini-4-live"))
    voice_name: str = field(default_factory=lambda: os.getenv("SYLVAN_VOICE", "Puck").strip())
    thinking_level: str = field(default_factory=lambda: os.getenv("SYLVAN_THINKING_LEVEL", "DYNAMIC").strip().upper())
    turbo_mode: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_TURBO", "true").strip().lower() != "false"
    )
    reasoning_model_id: str = field(
        default_factory=lambda: _role_model("SYLVAN_REASONING_MODEL", "gemini-3.5-flash-lite")
    )
    agent_model_id: str = field(
        default_factory=lambda: (
            os.getenv("SYLVAN_AGENT_MODEL", "").strip()
            or _role_model("SYLVAN_REASONING_MODEL", "gemini-3.5-flash-lite")
        )
    )
    agent_max_steps: int = field(
        default_factory=lambda: int(os.getenv("SYLVAN_AGENT_MAX_STEPS", "45"))
    )
    agent_escalation_model_id: str = field(
        default_factory=lambda: (
            os.getenv("SYLVAN_ESCALATION_MODEL", "").strip()
            or os.getenv("SYLVAN_AGENT_MODEL", "").strip()
            or _role_model("", "gemini-3.5-flash")
        )
    )
    # Dry run: Sylvan plans and shows what it would do, but no mouse/keyboard/file action runs.
    dry_run: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_DRY_RUN", "false").strip().lower() in ("1", "true", "yes")
    )
    # Background mode: click via UI Automation without moving the pointer; real clicks put it back.
    background_mode: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_BACKGROUND_MODE", "true").strip().lower() not in ("0", "false", "no")
    )
    # Learn lasting preferences from the user's own requests and add them to their profile (kept on this PC).
    learn_profile: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_LEARN", "true").strip().lower() not in ("0", "false", "no")
    )
    # Takeover: touching the mouse/keyboard pauses Sylvan until you stop for takeover_idle_s.
    takeover: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_TAKEOVER", "true").strip().lower() not in ("0", "false", "no")
    )
    takeover_idle_s: float = field(default_factory=lambda: float(os.getenv("SYLVAN_TAKEOVER_IDLE_S", "1.2")))
    takeover_max_wait_s: float = field(default_factory=lambda: float(os.getenv("SYLVAN_TAKEOVER_MAX_WAIT_S", "120")))
    # Push-to-talk: the mic only sends while this shortcut is held (pynput syntax: "`", "<ctrl>+<space>").
    # Off = hands-free: the mic is always open and Gemini decides when you have finished speaking.
    push_to_talk: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_PUSH_TO_TALK", "true").strip().lower() not in ("0", "false", "no")
    )
    ptt_key: str = field(default_factory=lambda: os.getenv("SYLVAN_PTT_KEY", "").strip() or "`")
    # Languages you speak, as BCP-47 codes ("en-US,ur-PK"). Empty = automatic detection, which can
    # write Urdu/Hindi speech in Punjabi, Telugu or Spanish. Passed to Gemini Live transcription.
    speech_languages: tuple[str, ...] = field(
        default_factory=lambda: parse_language_codes(os.getenv("SYLVAN_SPEECH_LANGUAGES", ""))
    )
    # Instant commands ("scroll down", "next tab", "volume up") run locally with no model call.
    instant_commands: bool = field(
        default_factory=lambda: os.getenv("SYLVAN_INSTANT_COMMANDS", "true").strip().lower() != "false"
    )
    # Model that locates on-screen targets for click_visual (Gemini is trained for 0-1000 boxes;
    # elsewhere prefer a vision model such as openai:gpt-5.1 or openrouter:qwen/qwen3-vl).
    grounding_model_id: str = field(
        default_factory=lambda: (
            os.getenv("SYLVAN_GROUNDING_MODEL", "").strip()
            or _grounding_default()
        )
    )
    extension_bridge_port: int = field(
        default_factory=lambda: int(os.getenv("SYLVAN_EXTENSION_PORT", "9223"))
    )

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
    idle_timeout_seconds: int = field(
        default_factory=lambda: max(30, int(os.getenv("SYLVAN_IDLE_TIMEOUT_SECONDS", "180")))
    )
    # Global hotkey that starts Sylvan and focuses the chatbox (pynput syntax). Ctrl+Space collides with
    # IDE autocomplete / IME switching for some users, so it is overridable.
    activate_hotkey: str = field(
        default_factory=lambda: os.getenv("SYLVAN_ACTIVATE_HOTKEY", "<ctrl>+<space>").strip() or "<ctrl>+<space>"
    )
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

    def gemini_ready(self) -> bool:
        """True if Gemini itself is reachable (a proxy URL or at least one Gemini API key)."""
        real_key = self.api_key and self.api_key != "your_api_key_here"
        return bool(self.proxy_url or real_key or self.api_keys)

    def model_roles(self) -> dict[str, str]:
        return {
            "live": self.model_id,
            "agent": self.agent_model_id,
            "reasoning": self.reasoning_model_id,
            "escalation": self.agent_escalation_model_id,
        }

    def fallback_spec(self):
        """Provider used for bare Gemini model names when Gemini has no key."""
        from sylvan.providers import default_provider, parse_model_spec, vendor_ready

        preferred = default_provider()
        if preferred is not None and not preferred.is_gemini:
            return preferred
        for raw in self.model_roles().values():
            spec = parse_model_spec(raw)
            if not spec.is_gemini and vendor_ready(spec.vendor)[0]:
                return spec
        return None

    def has_auth(self) -> bool:
        """Return True if the models Sylvan will call have credentials (Gemini or any other provider)."""
        if self.gemini_ready():
            return True
        from sylvan.providers import parse_model_spec, vendor_ready

        fallback = self.fallback_spec()
        for raw in self.model_roles().values():
            spec = parse_model_spec(raw)
            if spec.is_gemini:
                spec = fallback or spec
            if spec.is_gemini or not vendor_ready(spec.vendor)[0]:
                return False
        return True

    def backup_model(self, busy: bool = False) -> str:
        """A Gemini model to ask when a plan's model is slow or overloaded; "" when Gemini was not chosen for anything.

        ``busy``: the provider refused for now (rate limit, overload). Then Gemini also stands in for public services used
        with a key, such as OpenRouter. Never for a model picked for privacy (on this PC or a private server), and only
        while Gemini is the voice and hears everything anyway.
        """
        from sylvan.providers import LOCAL_VENDORS, PLAN_VENDORS, parse_model_spec
        from sylvan.providers.routing import BACKUP_FAST

        spec = parse_model_spec(self.agent_model_id)
        private = spec.vendor in LOCAL_VENDORS or spec.vendor in ("compat", "azure")
        wanted = spec.vendor in PLAN_VENDORS or (busy and not private and not spec.is_gemini)
        return BACKUP_FAST if wanted and self.gemini_ready() and parse_model_spec(self.model_id).is_gemini else ""

    def auth_hint(self) -> str:
        return (
            "No model credentials. Set GEMINI_API_KEY, or SYLVAN_PROVIDER=openai:<model> with OPENAI_API_KEY "
            "(also anthropic:, openrouter:, groq:, ollama: ...) in .env next to Sylvan."
        )

    def build_genai_client(self, api_key_override: str = ""):
        """Return a genai-compatible client that routes each model spec to its provider."""
        from sylvan.providers.routing import RoutingClient

        return RoutingClient(
            gemini_factory=lambda: self.build_gemini_client(api_key_override),
            gemini_ready=bool(api_key_override) or self.gemini_ready(),
            fallback=self.fallback_spec(),
        )

    def build_gemini_client(self, api_key_override: str = ""):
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


def provider_role_updates(provider: dict[str, Any]) -> dict[str, str]:
    """The .env changes for a provider chosen in Settings; {} when the choice did not change.

    Every role is written, so going back to Gemini really leaves the previous provider.
    """
    if not provider.get("changed"):
        return {}
    spec = str(provider.get("spec") or "")
    agent_only = bool(provider.get("agent_only"))
    return {
        "SYLVAN_PROVIDER": "" if agent_only else spec,
        "SYLVAN_AGENT_MODEL": spec if agent_only else "",
        "SYLVAN_REASONING_MODEL": spec if spec.startswith("chatgpt:") else "",
        "SYLVAN_ESCALATION_MODEL": "",
    }


def save_env_values(values: dict[str, str], env_path: Path | None = None) -> Path:
    """Update (or add) KEY=value lines in Sylvan's .env, keep every other line, and apply to os.environ.

    An empty value removes the setting from the process environment and writes ``KEY=``.
    """
    path = env_path or (PROJECT_ROOT / ".env")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pending = dict(values)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key in pending:
            out.append(f"{key}={pending.pop(key)}")
        else:
            out.append(line)
    for key, value in pending.items():
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    for key, value in values.items():
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)
    return path
