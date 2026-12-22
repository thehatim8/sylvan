"""Real-time PCM audio input/output engine with instant barge-in flush."""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from typing import Optional

import numpy as np
import sounddevice as sd


class AudioEngine:
    """Manages 16 kHz mic capture and 24 kHz speaker playback via sounddevice."""

    def __init__(
        self,
        input_rate: int = 16000,
        output_rate: int = 24000,
        channels: int = 1,
        chunk_frames: int = 512,
    ) -> None:
        self.input_rate = input_rate
        self.output_rate = output_rate
        self.channels = channels
        self.chunk_frames = chunk_frames

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
        self._out_buffer: deque[bytes] = deque()
        self._out_lock = threading.Lock()
        self._remainder = b""

        self._in_stream: Optional[sd.InputStream] = None
        self._out_stream: Optional[sd.OutputStream] = None
        self.muted = False
        self.speaker_muted = False
        # Push-to-talk key held: capture even while muted or right after playback (you chose to talk).
        self.ptt_open = False
        self.mic_error: Optional[str] = None
        self._running = False
        self._last_playback_end = 0.0

    def is_playing(self) -> bool:
        """Return True if speaker audio is currently queued or within 0.9s echo tail."""
        import time
        with self._out_lock:
            if self._out_buffer or self._remainder:
                self._last_playback_end = time.monotonic()
                return True
        return (time.monotonic() - self._last_playback_end) < 0.90

    def clear_input_queue(self) -> None:
        """Drain any stale mic frames (prevents speaker echo from triggering a repeat)."""
        while not self._mic_queue.empty():
            try:
                self._mic_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Open microphone and speaker streams."""
        if self._running:
            return
        self._loop = loop
        self._running = True

        def _on_mic(indata: np.ndarray, frames: int, time_info, status) -> None:
            if not self._running or self._loop is None:
                return
            if not self.ptt_open and (self.muted or self.is_playing()):
                return
            pcm = indata.tobytes()
            self._loop.call_soon_threadsafe(self._enqueue_mic_nonblocking, pcm)

        def _on_speaker(outdata: np.ndarray, frames: int, time_info, status) -> None:
            import time
            needed_bytes = frames * self.channels * 2  # int16 = 2 bytes
            had_audio = False
            with self._out_lock:
                buf = bytearray(self._remainder)
                while len(buf) < needed_bytes and self._out_buffer:
                    buf.extend(self._out_buffer.popleft())
                if buf:
                    had_audio = True
                if len(buf) >= needed_bytes:
                    chunk = bytes(buf[:needed_bytes])
                    self._remainder = bytes(buf[needed_bytes:])
                else:
                    chunk = bytes(buf) + b"\x00" * (needed_bytes - len(buf))
                    self._remainder = b""
            if had_audio:
                self._last_playback_end = time.monotonic()

            arr = np.frombuffer(chunk, dtype=np.int16).reshape(frames, self.channels)
            outdata[:] = arr

        self.mic_error = None

        def _open_input() -> Optional[sd.InputStream]:
            try:
                stream = sd.InputStream(
                    samplerate=self.input_rate,
                    channels=self.channels,
                    dtype="int16",
                    blocksize=self.chunk_frames,
                    callback=_on_mic,
                )
                stream.start()
                return stream
            except Exception as exc:
                # Refresh PortAudio device table once (fixes MME error 1 after Bluetooth/USB changes)
                try:
                    sd._terminate()
                    sd._initialize()
                    stream = sd.InputStream(
                        samplerate=self.input_rate,
                        channels=self.channels,
                        dtype="int16",
                        blocksize=self.chunk_frames,
                        callback=_on_mic,
                    )
                    stream.start()
                    return stream
                except Exception as retry_exc:
                    self.mic_error = str(retry_exc or exc)
                    return None

        def _open_output() -> Optional[sd.OutputStream]:
            for attempt in range(2):
                try:
                    stream = sd.OutputStream(
                        samplerate=self.output_rate,
                        channels=self.channels,
                        dtype="int16",
                        blocksize=self.chunk_frames,
                        callback=_on_speaker,
                    )
                    stream.start()
                    return stream
                except Exception:
                    if attempt == 0:
                        try:
                            sd._terminate()
                            sd._initialize()
                        except Exception:
                            pass
            return None

        self._in_stream = _open_input()
        self._out_stream = _open_output()

    def _enqueue_mic_nonblocking(self, pcm: bytes) -> None:
        if self._mic_queue.full():
            try:
                self._mic_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self._mic_queue.put_nowait(pcm)
        except asyncio.QueueFull:
            pass

    async def read_mic_chunk(self) -> bytes:
        """Await the next 16 kHz PCM audio chunk from the microphone."""
        return await self._mic_queue.get()

    def set_speaker_muted(self, muted: bool) -> None:
        """Mute or unmute agent speaker playback immediately."""
        self.speaker_muted = bool(muted)
        if self.speaker_muted:
            self.clear_output_buffer()

    def enqueue_playback(self, pcm_24khz: bytes) -> None:
        """Queue 24 kHz int16 PCM audio from Gemini for speaker playback."""
        if not pcm_24khz or self.speaker_muted:
            return
        with self._out_lock:
            self._out_buffer.append(pcm_24khz)

    def clear_output_buffer(self) -> None:
        """Immediately flush queued playback audio (used on barge-in or kill switch)."""
        with self._out_lock:
            self._out_buffer.clear()
            self._remainder = b""

    def stop(self) -> None:
        """Close audio streams and clear buffers."""
        self._running = False
        self.clear_output_buffer()
        for stream in (self._in_stream, self._out_stream):
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
        self._in_stream = None
        self._out_stream = None
