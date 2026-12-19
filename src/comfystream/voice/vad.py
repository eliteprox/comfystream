"""Energy-based server VAD with OpenAI ``turn_detection`` semantics.

Input is 16 kHz mono int16 PCM in any chunk size. The detector works on 20 ms
windows. ``threshold`` (0..1) maps linearly onto -60..-10 dBFS, so the default
0.5 is about -35 dBFS: quiet room noise stays below it, speech close to a
browser microphone with echo cancellation sits above it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

SAMPLE_RATE = 16000
WINDOW_SAMPLES = 320  # 20 ms
WINDOW_MS = 20
FLOOR_DBFS = -60.0
CEIL_DBFS = -10.0
# Speech must hold this long before speech_started fires, so clicks and
# keyboard taps do not interrupt a response.
MIN_SPEECH_MS = 120
# A committed utterance longer than this is cut and committed anyway.
MAX_UTTERANCE_S = 30.0


@dataclass(frozen=True, slots=True)
class TurnDetection:
    threshold: float = 0.5
    prefix_padding_ms: int = 300
    silence_duration_ms: int = 500
    create_response: bool = True
    interrupt_response: bool = True
    # Set for ``semantic_vad``, which is served as a silence that suits the eagerness.
    eagerness: str | None = None

    @property
    def type(self) -> str:
        return "server_vad" if self.eagerness is None else "semantic_vad"

    def to_json(self) -> dict:
        if self.eagerness is not None:
            return {
                "type": self.type,
                "eagerness": self.eagerness,
                "create_response": self.create_response,
                "interrupt_response": self.interrupt_response,
            }
        return {
            "type": self.type,
            "threshold": self.threshold,
            "prefix_padding_ms": self.prefix_padding_ms,
            "silence_duration_ms": self.silence_duration_ms,
            "create_response": self.create_response,
            "interrupt_response": self.interrupt_response,
        }


@dataclass(slots=True)
class VadEvent:
    kind: str  # "speech_started" | "speech_stopped"
    audio_ms: int
    audio: np.ndarray | None = None  # committed utterance on speech_stopped


def window_level(window: np.ndarray) -> float:
    """0..1 loudness of an int16 window on the -60..-10 dBFS scale."""
    if window.size == 0:
        return 0.0
    samples = window.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(samples * samples)))
    dbfs = 20.0 * np.log10(max(rms, 1e-9))
    return float(np.clip((dbfs - FLOOR_DBFS) / (CEIL_DBFS - FLOOR_DBFS), 0.0, 1.0))


@dataclass(slots=True)
class ServerVad:
    config: TurnDetection = field(default_factory=TurnDetection)
    _pending: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int16))
    _prefix: list[np.ndarray] = field(default_factory=list)
    _utterance: list[np.ndarray] = field(default_factory=list)
    _speaking: bool = False
    _voiced_ms: int = 0
    _silence_ms: int = 0
    _utterance_ms: int = 0
    _clock_ms: int = 0

    @property
    def speaking(self) -> bool:
        return self._speaking

    def reset(self) -> None:
        self._pending = np.zeros(0, dtype=np.int16)
        self._prefix.clear()
        self._utterance.clear()
        self._speaking = False
        self._voiced_ms = 0
        self._silence_ms = 0
        self._utterance_ms = 0

    def feed(self, pcm: np.ndarray) -> list[VadEvent]:
        """Consume 16 kHz int16 PCM and return the turn events it completes."""
        data = np.concatenate([self._pending, pcm.astype(np.int16, copy=False)])
        events: list[VadEvent] = []
        offset = 0
        while offset + WINDOW_SAMPLES <= data.size:
            window = data[offset : offset + WINDOW_SAMPLES]
            offset += WINDOW_SAMPLES
            self._clock_ms += WINDOW_MS
            event = self._step(window)
            if event is not None:
                events.append(event)
        self._pending = data[offset:].copy()
        return events

    def _step(self, window: np.ndarray) -> VadEvent | None:
        voiced = window_level(window) >= self.config.threshold
        if not self._speaking:
            self._prefix.append(window)
            # Padding is measured before speech onset, and onset is only
            # confirmed MIN_SPEECH_MS later, so keep both.
            max_prefix = (self.config.prefix_padding_ms + MIN_SPEECH_MS) // WINDOW_MS
            del self._prefix[: max(0, len(self._prefix) - max_prefix)]
            self._voiced_ms = self._voiced_ms + WINDOW_MS if voiced else 0
            if self._voiced_ms < MIN_SPEECH_MS:
                return None
            self._speaking = True
            self._silence_ms = 0
            self._utterance = list(self._prefix)
            self._utterance_ms = len(self._utterance) * WINDOW_MS
            self._prefix.clear()
            return VadEvent("speech_started", self._clock_ms - self._utterance_ms)

        self._utterance.append(window)
        self._utterance_ms += WINDOW_MS
        self._silence_ms = 0 if voiced else self._silence_ms + WINDOW_MS
        if (
            self._silence_ms < self.config.silence_duration_ms
            and self._utterance_ms < MAX_UTTERANCE_S * 1000
        ):
            return None
        audio = np.concatenate(self._utterance)
        self._speaking = False
        self._voiced_ms = 0
        self._utterance = []
        self._utterance_ms = 0
        return VadEvent("speech_stopped", self._clock_ms, audio)

    def take_buffer(self) -> np.ndarray:
        """Manual commit: return everything buffered for the current turn."""
        parts = self._utterance if self._speaking else self._prefix
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
        self.reset()
        return audio
