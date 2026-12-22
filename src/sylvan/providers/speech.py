"""Speech for providers without a native live audio session.

* Speech to text (SYLVAN_STT): ``openai:gpt-4o-mini-transcribe``, ``groq:whisper-large-v3-turbo``,
  ``local:http://127.0.0.1:8178/v1`` (a whisper.cpp server: audio never leaves the PC) or ``off``.
* Text to speech (SYLVAN_TTS): ``openai:gpt-4o-mini-tts`` (voice: SYLVAN_TTS_VOICE) or ``off``.

Both default to the first vendor with a key; with none, voice input is off and replies are text.
"""

from __future__ import annotations

import io
import ipaddress
import os
import wave
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

import httpx

from sylvan.providers import parse_model_spec, vendor_api_key, vendor_base_url

_DEFAULT_STT = (("openai", "gpt-4o-mini-transcribe"), ("groq", "whisper-large-v3-turbo"))


def pcm_to_wav(pcm: bytes, rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buf.getvalue()


def _is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class SpeechToText:
    base_url: str
    model: str
    api_key: str
    label: str

    @classmethod
    def from_env(cls) -> Optional["SpeechToText"]:
        raw = os.getenv("SYLVAN_STT", "").strip()
        if raw.lower() == "off":
            return None
        if raw.lower().startswith("local:"):
            url = raw.split(":", 1)[1].strip().rstrip("/")
            if not _is_loopback(url):
                # "local" promises the audio stays on this PC: refuse anything else.
                raise ValueError(f"SYLVAN_STT local server must be on 127.0.0.1/localhost, got {url}")
            return cls(url, os.getenv("SYLVAN_STT_MODEL", "whisper-1"), "", "local whisper")
        if raw:
            spec = parse_model_spec(raw)
            return cls(vendor_base_url(spec.vendor), spec.model, vendor_api_key(spec.vendor), str(spec))
        for vendor, model in _DEFAULT_STT:
            if vendor_api_key(vendor):
                return cls(vendor_base_url(vendor), model, vendor_api_key(vendor), f"{vendor}:{model}")
        return None

    async def transcribe(self, pcm: bytes, rate: int = 16000, language: str = "") -> str:
        files = {"file": ("speech.wav", pcm_to_wav(pcm, rate), "audio/wav")}
        data = {"model": self.model}
        language = language or os.getenv("SYLVAN_STT_LANGUAGE", "").strip()
        if not language:
            # One spoken language set in SYLVAN_SPEECH_LANGUAGES pins Whisper too ("ur-PK" -> "ur");
            # with several, Whisper's own detection is better than forcing one of them.
            from sylvan.config import parse_language_codes

            codes = parse_language_codes(os.getenv("SYLVAN_SPEECH_LANGUAGES", ""))
            if len(codes) == 1:
                language = codes[0].split("-")[0].lower()
        if language:
            data["language"] = language
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        # trust_env=False: a proxy must never see audio meant for a local server.
        async with httpx.AsyncClient(timeout=30.0, trust_env=not self.label.startswith("local"),
                                     follow_redirects=False) as http:
            resp = await http.post(f"{self.base_url}/audio/transcriptions", headers=headers, data=data, files=files)
        if resp.status_code >= 300:
            raise RuntimeError(f"speech to text HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return str(resp.json().get("text") or "").strip()
        except ValueError:
            return resp.text.strip()


@dataclass(frozen=True)
class TextToSpeech:
    base_url: str
    model: str
    api_key: str
    voice: str

    @classmethod
    def from_env(cls) -> Optional["TextToSpeech"]:
        raw = os.getenv("SYLVAN_TTS", "").strip()
        if raw.lower() == "off":
            return None
        spec = parse_model_spec(raw) if raw else None
        if spec is None or spec.is_gemini:
            if not vendor_api_key("openai"):
                return None
            spec = parse_model_spec("openai:gpt-4o-mini-tts")
        key = vendor_api_key(spec.vendor)
        if not key and spec.vendor not in ("ollama", "lmstudio", "vllm", "compat"):
            return None
        return cls(vendor_base_url(spec.vendor), spec.model, key, os.getenv("SYLVAN_TTS_VOICE", "alloy").strip() or "alloy")

    async def synthesize(self, text: str, voice: str = "") -> bytes:
        """Return 24 kHz mono 16-bit PCM (what the speaker queue plays)."""
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        payload = {"model": self.model, "voice": voice or self.voice, "input": text[:4000], "response_format": "pcm"}
        async with httpx.AsyncClient(timeout=30.0) as http:
            resp = await http.post(f"{self.base_url}/audio/speech", headers=headers, json=payload)
        if resp.status_code >= 300:
            raise RuntimeError(f"text to speech HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.content
