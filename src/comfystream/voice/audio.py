"""WebRTC audio plumbing: inbound resampling and the paced outbound speech track."""

from __future__ import annotations

import asyncio
import time
from fractions import Fraction
from typing import Callable

import av
import numpy as np
from aiortc import MediaStreamTrack

from comfystream.voice.engines import OUTPUT_RATE, STT_RATE

FRAME_SAMPLES = OUTPUT_RATE // 50  # 20 ms
FRAME_S = FRAME_SAMPLES / OUTPUT_RATE
TIME_BASE = Fraction(1, OUTPUT_RATE)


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
