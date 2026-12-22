"""A Gemini-Live-shaped session for models that only have a request/response API.

SylvanLiveClient talks to a Live session through four calls (send_client_content,
send_realtime_input, send_tool_response, receive). This class implements the same calls on top
of any ``generate_content`` backend:

* typed turns and tool results start a model request; the latest screen frame rides along;
* microphone audio is endpointed locally (energy VAD) and transcribed with SYLVAN_STT;
* replies come back as output transcriptions (plus TTS audio when SYLVAN_TTS is set);
* tool calls come back as ``LiveServerToolCall`` messages, exactly like Gemini Live.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

import numpy as np
from google.genai import types

from sylvan import telemetry
from sylvan.providers.speech import SpeechToText, TextToSpeech
from sylvan.providers.translate import normalize_contents

_LOG = logging.getLogger("sylvan.providers")

GenerateFn = Callable[[str, list[types.Content], types.GenerateContentConfig], Awaitable[Any]]
InstantHandler = Callable[[str], Awaitable[bool]]

_MAX_CONTENTS = 48
_MAX_IMAGES = 2


def _msg(**server_content: Any) -> types.LiveServerMessage:
    return types.LiveServerMessage(server_content=types.LiveServerContent(**server_content))


class _Endpointer:
    """Energy-based end-of-speech detection on 16 kHz int16 chunks."""

    def __init__(self, rate: int = 16000, threshold: float = 350.0, silence_s: float = 0.75,
                 min_speech_s: float = 0.3, max_s: float = 30.0, preroll_s: float = 0.3) -> None:
        self.rate = rate
        self.threshold = threshold
        self.silence_s = silence_s
        self.min_speech_s = min_speech_s
        self.max_s = max_s
        self.preroll_bytes = int(preroll_s * rate) * 2
        self._pre = bytearray()
        self._buf = bytearray()
        self._speaking = False
        self._voiced_s = 0.0
        self._silence_s = 0.0

    def feed(self, pcm: bytes) -> Optional[bytes]:
        """Return a finished utterance, or None while it is still going (or silence)."""
        if not pcm:
            return None
        samples = np.frombuffer(pcm, dtype=np.int16)
        dur = samples.size / float(self.rate)
        loud = samples.size > 0 and float(np.abs(samples).mean()) > self.threshold
        if not self._speaking:
            self._pre.extend(pcm)
            if len(self._pre) > self.preroll_bytes:
                del self._pre[: len(self._pre) - self.preroll_bytes]
            if loud:
                self._speaking = True
                self._buf = bytearray(self._pre)
                self._voiced_s = dur
                self._silence_s = 0.0
            return None
        self._buf.extend(pcm)
        if loud:
            self._voiced_s += dur
            self._silence_s = 0.0
        else:
            self._silence_s += dur
        total_s = len(self._buf) / 2 / self.rate
        if self._silence_s >= self.silence_s or total_s >= self.max_s:
            utterance = bytes(self._buf)
            enough = self._voiced_s >= self.min_speech_s
            self.reset()
            return utterance if enough else None
        return None

    def flush(self) -> Optional[bytes]:
        """End the utterance now (push-to-talk released): return it if it had enough speech."""
        if not self._speaking:
            self.reset()
            return None
        utterance = bytes(self._buf)
        enough = self._voiced_s >= self.min_speech_s
        self.reset()
        return utterance if enough else None

    def reset(self) -> None:
        self._pre.clear()
        self._buf = bytearray()
        self._speaking = False
        self._voiced_s = 0.0
        self._silence_s = 0.0


class TurnLiveSession:
    def __init__(
        self,
        model: str,
        live_config: Any,
        generate: GenerateFn,
        stt: Optional[SpeechToText] = None,
        tts: Optional[TextToSpeech] = None,
    ) -> None:
        self.model = model
        self._generate = generate
        system = getattr(live_config, "system_instruction", None) if live_config is not None else None
        tools = getattr(live_config, "tools", None) if live_config is not None else None
        self._gen_config = types.GenerateContentConfig(system_instruction=system, tools=tools, temperature=0.3)
        modalities = [str(m).upper() for m in (getattr(live_config, "response_modalities", None) or [])]
        self._wants_audio = any("AUDIO" in m for m in modalities)
        self.stt = stt
        self.tts = tts if self._wants_audio else None
        self.history: list[types.Content] = []
        self._queue: asyncio.Queue[types.LiveServerMessage] = asyncio.Queue()
        self._frame: Optional[bytes] = None
        self._frame_fresh = False
        self._gen_task: Optional[asyncio.Task[None]] = None
        self._stt_tasks: set[asyncio.Task[None]] = set()
        self._vad = _Endpointer()
        self._warned_no_stt = False
        self.closed = False
        # Set by the client: handle a transcribed request locally (instant commands); True = handled.
        self.instant_handler: Optional[InstantHandler] = None
        # Set by the client: show errors/notices even when spoken replies are muted.
        self.on_notice: Optional[Callable[[str], None]] = None

    # ------------------------------------------------------------ Live API surface

    async def send_client_content(self, turns: Any = None, turn_complete: bool = True) -> None:
        for content in normalize_contents(turns):
            self.history.append(types.Content(role="user", parts=list(content.parts or [])))
        if turn_complete:
            self._attach_frame("[Current screen]")
            self._start_generation()

    async def send_realtime_input(self, *, audio: Any = None, video: Any = None, text: Optional[str] = None,
                                  media: Any = None, activity_start: Any = None, activity_end: Any = None,
                                  **_: Any) -> None:
        blob = video or media
        if blob is not None and getattr(blob, "data", None):
            mime = str(getattr(blob, "mime_type", "") or "")
            if mime.startswith("image/"):
                self._frame = blob.data
                self._frame_fresh = True
        if audio is not None and getattr(audio, "data", None):
            utterance = self._vad.feed(audio.data)
            if utterance:
                task = asyncio.create_task(self._handle_utterance(utterance))
                self._stt_tasks.add(task)
                task.add_done_callback(self._stt_tasks.discard)
        if activity_start is not None:
            self._vad.reset()
        if activity_end is not None:
            # Push-to-talk released: the utterance ends now, not after the silence timeout.
            utterance = self._vad.flush()
            if utterance:
                task = asyncio.create_task(self._handle_utterance(utterance))
                self._stt_tasks.add(task)
                task.add_done_callback(self._stt_tasks.discard)
        if text:
            await self.send_client_content(types.Content(role="user", parts=[types.Part.from_text(text=text)]))

    async def send_tool_response(self, function_responses: Any = None, **_: Any) -> None:
        responses = function_responses if isinstance(function_responses, (list, tuple)) else [function_responses]
        parts = [types.Part(function_response=fr) for fr in responses if fr is not None]
        if parts:
            self.history.append(types.Content(role="user", parts=parts))
        self._attach_frame("[Screen after the action]")
        self._start_generation()

    async def receive(self):  # noqa: ANN201 - async generator like genai's AsyncSession.receive
        while not self.closed:
            msg = await self._queue.get()
            yield msg
            sc = msg.server_content
            if sc is not None and sc.turn_complete:
                return

    async def close(self) -> None:
        self.closed = True
        if self._gen_task is not None and not self._gen_task.done():
            self._gen_task.cancel()
        for task in list(self._stt_tasks):
            task.cancel()

    # ------------------------------------------------------------ internals

    def _attach_frame(self, label: str) -> None:
        if self._frame and self._frame_fresh:
            self.history.append(types.Content(role="user", parts=[
                types.Part.from_text(text=label),
                types.Part.from_bytes(data=self._frame, mime_type="image/jpeg"),
            ]))
            self._frame_fresh = False

    def _start_generation(self) -> None:
        if self._gen_task is not None and not self._gen_task.done():
            # A new user turn replaces a reply still being generated (barge-in).
            self._gen_task.cancel()
        self._gen_task = asyncio.create_task(self._run_generation())

    def _notice(self, text: str) -> None:
        """Errors and notices: via on_notice when set (always visible), else as reply text."""
        if self.on_notice is not None:
            try:
                self.on_notice(text)
                self._queue.put_nowait(_msg(turn_complete=True))
                return
            except Exception:
                pass
        self._queue.put_nowait(_msg(output_transcription=types.Transcription(text=text), turn_complete=True))

    async def _handle_utterance(self, pcm: bytes) -> None:
        if self.stt is None:
            if not self._warned_no_stt:
                self._warned_no_stt = True
                self._notice("Voice input needs a speech-to-text provider (set SYLVAN_STT, or add an OpenAI/Groq "
                             "key). Type your request for now.")
            return
        started = time.perf_counter()
        try:
            text = await self.stt.transcribe(pcm)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("STT failed: %s", exc)
            self._notice(f"Speech to text failed: {str(exc)[:160]}")
            return
        telemetry.record("stt", name=self.stt.label, ms=round((time.perf_counter() - started) * 1000, 1),
                         audio_s=round(len(pcm) / 32000, 2))
        if not text.strip():
            return
        self._queue.put_nowait(_msg(input_transcription=types.Transcription(text=text)))
        if self.instant_handler is not None:
            try:
                if await self.instant_handler(text):
                    self._queue.put_nowait(_msg(turn_complete=True))
                    return
            except Exception as exc:  # noqa: BLE001 - fall back to the model
                _LOG.warning("instant handler failed: %s", exc)
        await self.send_client_content(types.Content(role="user", parts=[types.Part.from_text(text=text)]))

    def _trimmed_history(self) -> list[types.Content]:
        hist = self.history
        if len(hist) > _MAX_CONTENTS:
            # Cut at a plain user turn so no tool response loses its call.
            cut = len(hist) - _MAX_CONTENTS
            while cut < len(hist):
                c = hist[cut]
                if (c.role or "user") == "user" and not any(p.function_response for p in (c.parts or [])):
                    break
                cut += 1
            self.history = hist = hist[cut:]
        # Keep only the newest screenshots: old frames cost tokens and add nothing.
        out: list[types.Content] = []
        images_left = _MAX_IMAGES
        for content in reversed(hist):
            parts = list(content.parts or [])
            if any(p.inline_data for p in parts):
                if images_left > 0:
                    images_left -= 1
                else:
                    parts = [p if not p.inline_data else types.Part.from_text(text="[older screenshot omitted]")
                             for p in parts]
                    content = types.Content(role=content.role, parts=parts)
            out.append(content)
        out.reverse()
        return out

    async def _run_generation(self) -> None:
        try:
            resp = await self._generate(self.model, self._trimmed_history(), self._gen_config)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report on the transcript, keep the session
            _LOG.warning("turn model failed: %s", exc)
            self._notice(f"Model error: {str(exc)[:240]}")
            return
        candidates = getattr(resp, "candidates", None) or []
        content = candidates[0].content if candidates and candidates[0].content else types.Content(role="model", parts=[])
        content.role = "model"
        self.history.append(content)
        parts = list(content.parts or [])
        text = "\n".join(p.text for p in parts if p.text and not p.thought).strip()
        calls = [p.function_call for p in parts if p.function_call is not None]
        if text:
            if self.tts is not None:
                try:
                    pcm = await self.tts.synthesize(text)
                    if pcm:
                        self._queue.put_nowait(_msg(model_turn=types.Content(role="model", parts=[
                            types.Part(inline_data=types.Blob(data=pcm, mime_type="audio/pcm;rate=24000"))])))
                except Exception as exc:  # noqa: BLE001 - text still shows
                    _LOG.warning("TTS failed: %s", exc)
            self._queue.put_nowait(_msg(output_transcription=types.Transcription(text=text)))
        if calls:
            self._queue.put_nowait(types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=calls)))
        else:
            self._queue.put_nowait(_msg(turn_complete=True))


class TurnLiveConnect:
    """Async context manager returned by ``RoutingClient.aio.live.connect`` for non-Gemini models."""

    def __init__(self, model: str, config: Any, generate: GenerateFn) -> None:
        self._model = model
        self._config = config
        self._generate = generate
        self._session: Optional[TurnLiveSession] = None

    async def __aenter__(self) -> TurnLiveSession:
        try:
            stt = SpeechToText.from_env()
        except ValueError as exc:
            _LOG.warning("%s", exc)
            stt = None
        self._session = TurnLiveSession(self._model, self._config, self._generate, stt=stt, tts=TextToSpeech.from_env())
        return self._session

    async def __aexit__(self, *exc: Any) -> None:
        if self._session is not None:
            await self._session.close()
