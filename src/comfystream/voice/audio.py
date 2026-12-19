"""Audio plumbing for both transports.

WebRTC: inbound frame resampling and the paced outbound speech track.
WebSocket: base64 PCM16 and G.711 codecs, a streaming resampler, and a playback clock that
estimates what the caller is still playing (the caller owns playback there).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import time
from fractions import Fraction
from typing import Any, Callable, Protocol

import av
import numpy as np
from aiortc import MediaStreamTrack

from comfystream.voice.engines import OUTPUT_RATE, STT_RATE

FRAME_SAMPLES = OUTPUT_RATE // 50  # 20 ms
FRAME_S = FRAME_SAMPLES / OUTPUT_RATE
TIME_BASE = Fraction(1, OUTPUT_RATE)
DELTAS_PER_S = 5  # 200 ms of audio per response.output_audio.delta


class AudioOutput(Protocol):
    """Where the agent's synthesized speech (48 kHz int16) goes."""

    @property
    def playing(self) -> bool: ...

    @property
    def queued_ms(self) -> int: ...

    def push(self, pcm48k: np.ndarray) -> None: ...

    def clear(self) -> bool: ...

    def stop(self) -> None: ...


def _mulaw_levels() -> np.ndarray:
    code = ~np.arange(256, dtype=np.int32) & 0xFF
    magnitude = ((((code & 0x0F) << 3) + 0x84) << ((code & 0x70) >> 4)) - 0x84
    return np.where(code & 0x80, -magnitude, magnitude).astype(np.int16)


def _alaw_levels() -> np.ndarray:
    code = np.arange(256, dtype=np.int32) ^ 0x55
    segment = (code & 0x70) >> 4
    step = (code & 0x0F) << 4
    magnitude = np.where(segment == 0, step + 8, (step + 0x108) << np.maximum(segment - 1, 0))
    return np.where(code & 0x80, magnitude, -magnitude).astype(np.int16)


class _G711:
    """One G.711 law: a byte names one of 256 levels, and a sample takes the nearest."""

    def __init__(self, levels: np.ndarray) -> None:
        self._levels = levels
        self._codes = np.argsort(levels, kind="stable").astype(np.uint8)
        ordered = levels[self._codes].astype(np.int32)
        self._edges = (ordered[:-1] + ordered[1:]) / 2

    def decode(self, data: bytes) -> np.ndarray:
        return self._levels[np.frombuffer(data, dtype=np.uint8)]

    def encode(self, samples: np.ndarray) -> bytes:
        return self._codes[np.searchsorted(self._edges, samples, side="right")].tobytes()


_G711_LAWS = {"audio/pcmu": _G711(_mulaw_levels()), "audio/pcma": _G711(_alaw_levels())}


def decode_audio(audio: Any, audio_format: str = "audio/pcm") -> np.ndarray:
    """Base64 in a wire format -> int16 samples at that format's rate. Raises ValueError."""
    if not isinstance(audio, str) or not audio:
        raise ValueError("audio must be a non-empty base64 string")
    try:
        data = base64.b64decode(audio, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("audio is not valid base64") from exc
    if audio_format in _G711_LAWS:
        return _G711_LAWS[audio_format].decode(data)
    if len(data) % 2:
        raise ValueError("PCM16 audio must have an even number of bytes")
    return np.frombuffer(data, dtype="<i2").astype(np.int16)


def encode_audio(samples: np.ndarray, audio_format: str = "audio/pcm") -> str:
    law = _G711_LAWS.get(audio_format)
    data = law.encode(samples) if law else samples.astype("<i2", copy=False).tobytes()
    return base64.b64encode(data).decode("ascii")


class PcmResampler:
    """Streaming int16 mono resampler. Keeps filter state across chunks, so
    20 ms appends resample without a click at every boundary."""

    def __init__(self, source_rate: int, target_rate: int) -> None:
        self._source_rate = source_rate
        self._resampler = (
            None
            if source_rate == target_rate
            else av.AudioResampler(format="s16", layout="mono", rate=target_rate)
        )

    def __call__(self, samples: np.ndarray) -> np.ndarray:
        if self._resampler is None or samples.size == 0:
            return samples
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = self._source_rate
        out = [f.to_ndarray().reshape(-1) for f in self._resampler.resample(frame)]
        return np.concatenate(out).astype(np.int16) if out else np.zeros(0, dtype=np.int16)


class PlaybackClock:
    """WebSocket audio out keeps no samples: the caller plays what it is sent.

    This only estimates whether the caller is still playing, from how much audio
    went out and when, so server VAD can count a barge-in during speech.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._end = 0.0

    @property
    def playing(self) -> bool:
        return self._clock() < self._end

    @property
    def queued_ms(self) -> int:
        return max(0, round((self._end - self._clock()) * 1000))

    def push(self, pcm48k: np.ndarray) -> None:
        if pcm48k.size:
            self._end = max(self._end, self._clock()) + pcm48k.size / OUTPUT_RATE

    def clear(self) -> bool:
        was_playing = self.playing
        self._end = 0.0
        return was_playing

    def stop(self) -> None:
        self._end = 0.0


class InboundResampler:
    """aiortc AudioFrame (any rate/layout) -> 16 kHz mono int16 for VAD and STT."""

    def __init__(self) -> None:
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=STT_RATE)

    def __call__(self, frame: av.AudioFrame) -> np.ndarray:
        frame.pts = None
        out = [f.to_ndarray().reshape(-1) for f in self._resampler.resample(frame)]
        return np.concatenate(out).astype(np.int16) if out else np.zeros(0, dtype=np.int16)


class SpeechTrack(MediaStreamTrack):
    """Outbound 48 kHz mono track. Queued PCM plays in order, silence otherwise.

    ``on_started`` fires when queued speech begins playing and ``on_stopped``
    when the queue drains, mirroring OpenAI's output_audio_buffer events.
    """

    kind = "audio"

    def __init__(
        self,
        on_started: Callable[[], None] | None = None,
        on_stopped: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._buffer = np.zeros(0, dtype=np.int16)
        self._pts = 0
        self._start: float | None = None
        self._playing = False
        self._on_started = on_started
        self._on_stopped = on_stopped

    @property
    def playing(self) -> bool:
        return self._playing or self._buffer.size > 0

    @property
    def queued_ms(self) -> int:
        return int(self._buffer.size * 1000 / OUTPUT_RATE)

    def push(self, pcm48k: np.ndarray) -> None:
        if pcm48k.size:
            self._buffer = np.concatenate([self._buffer, pcm48k.astype(np.int16, copy=False)])

    def clear(self) -> bool:
        """Drop queued speech (barge-in). Returns whether anything was audible."""
        was_playing = self.playing
        self._buffer = np.zeros(0, dtype=np.int16)
        if self._playing:
            self._playing = False
            if self._on_stopped is not None:
                self._on_stopped()
        return was_playing

    def next_chunk(self) -> np.ndarray:
        """Pop one 20 ms frame of samples, padding with silence."""
        chunk = self._buffer[:FRAME_SAMPLES]
        self._buffer = self._buffer[FRAME_SAMPLES:]
        audible = chunk.size > 0
        if audible and not self._playing:
            self._playing = True
            if self._on_started is not None:
                self._on_started()
        elif not audible and self._playing:
            self._playing = False
            if self._on_stopped is not None:
                self._on_stopped()
        if chunk.size < FRAME_SAMPLES:
            chunk = np.concatenate([chunk, np.zeros(FRAME_SAMPLES - chunk.size, dtype=np.int16)])
        return chunk

    async def recv(self) -> av.AudioFrame:
        if self.readyState != "live":
            raise asyncio.CancelledError
        now = time.monotonic()
        if self._start is None:
            self._start = now
        else:
            wait = self._start + (self._pts / OUTPUT_RATE) - now
            if wait > 0:
                await asyncio.sleep(wait)
        frame = av.AudioFrame.from_ndarray(
            self.next_chunk().reshape(1, -1), format="s16", layout="mono"
        )
        frame.sample_rate = OUTPUT_RATE
        frame.pts = self._pts
        frame.time_base = TIME_BASE
        self._pts += FRAME_SAMPLES
        return frame
