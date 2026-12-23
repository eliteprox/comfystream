"""Speech-to-text, LLM and text-to-speech engines behind small protocols.

The agent only depends on the protocols, so tests inject fakes and a deployment
can swap an engine (for example a ComfyUI-workflow TTS) without touching the
session logic.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

import av
import numpy as np
from aiohttp import ClientSession, ClientTimeout

log = logging.getLogger("comfystream.voice.engines")

OUTPUT_RATE = 48000
STT_RATE = 16000
LLM_TIMEOUT_S = 120.0
ONNX_PROVIDERS = {
    "cpu": ["CPUExecutionProvider"],
    "cuda": ["CUDAExecutionProvider", "CPUExecutionProvider"],
}


def onnx_providers(device: str) -> list[Any]:
    """onnxruntime providers for "cpu", "cuda" or "cuda:N" (the Nth visible GPU)."""
    kind, sep, index = device.partition(":")
    if kind not in ONNX_PROVIDERS or (sep and (kind != "cuda" or not index.isdigit())):
        raise ValueError(f"tts device must be cpu, cuda or cuda:N, not {device!r}")
    if kind == "cuda":
        return [("CUDAExecutionProvider", {"device_id": int(index or 0)}), "CPUExecutionProvider"]
    return list(ONNX_PROVIDERS[kind])
# OpenAI Realtime voice names mapped onto Kokoro v1.0 voices. Kokoro voice ids
# (af_heart, bm_george, ...) are accepted directly as well.
KOKORO_VOICES = {
    "alloy": "af_alloy",
    "ash": "am_adam",
    "ballad": "bm_george",
    "cedar": "am_fenrir",
    "coral": "af_heart",
    "echo": "am_echo",
    "fable": "bm_fable",
    "marin": "af_bella",
    "nova": "af_nova",
    "onyx": "am_onyx",
    "sage": "af_sky",
    "shimmer": "af_nicole",
    "verse": "am_michael",
}


class SpeechToText(Protocol):
    name: str

    async def transcribe(self, pcm16k: np.ndarray, language: str | None = None) -> str: ...


class TextToSpeech(Protocol):
    name: str

    def voices(self) -> list[str]: ...

    async def synthesize(self, text: str, voice: str, speed: float = 1.0) -> np.ndarray:
        """Return 48 kHz mono int16 PCM."""
        ...


@dataclass(slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str


@dataclass(slots=True)
class LlmDelta:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    # Why the model stopped, on the last delta: "length" is the token limit.
    finish_reason: str | None = None


class ChatModel(Protocol):
    name: str

    def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        tool_choice: Any,
        temperature: float,
        max_tokens: int | None,
    ) -> AsyncIterator[LlmDelta]: ...


def resample_pcm(samples: np.ndarray, sample_rate: int, target_rate: int) -> np.ndarray:
    """float32 or int16 mono at any rate -> int16 mono at ``target_rate`` (one shot, flushed)."""
    if samples.dtype != np.int16:
        samples = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
    if samples.size == 0 or sample_rate == target_rate:
        return samples
    frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
    frame.sample_rate = sample_rate
    resampler = av.AudioResampler(format="s16", layout="mono", rate=target_rate)
    out = [f.to_ndarray().reshape(-1) for f in resampler.resample(frame)]
    out += [f.to_ndarray().reshape(-1) for f in resampler.resample(None)]
    return np.concatenate(out).astype(np.int16) if out else np.zeros(0, dtype=np.int16)


def resample_to_output(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    """float32 or int16 mono at any rate -> 48 kHz mono int16."""
    return resample_pcm(samples, sample_rate, OUTPUT_RATE)


class FasterWhisperSTT:
    """faster-whisper on the pinned GPU. One model, transcriptions serialized."""

    def __init__(self, model: str, device: str = "cuda", compute_type: str = "float16"):
        self.name = model
        self._model_id = model
        self._device = device
        self._compute_type = compute_type
        self._model: Any = None
        self._lock = asyncio.Lock()

    def load(self) -> None:
        from faster_whisper import WhisperModel

        # CTranslate2 takes the GPU as a separate index: "cuda:1" -> ("cuda", 1).
        device, _, index = self._device.partition(":")
        self._model = WhisperModel(
            self._model_id,
            device=device,
            device_index=int(index or 0),
            compute_type=self._compute_type,
        )

    def _run(self, audio: np.ndarray, language: str | None) -> str:
        segments, _info = self._model.transcribe(
            audio,
            language=language,
            beam_size=1,
            condition_on_previous_text=False,
            vad_filter=False,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()

    async def transcribe(self, pcm16k: np.ndarray, language: str | None = None) -> str:
        if self._model is None:
            raise RuntimeError("speech-to-text model is not loaded")
        audio = pcm16k.astype(np.float32) / 32768.0
        async with self._lock:
            return await asyncio.to_thread(self._run, audio, language)


class KokoroTTS:
    """Kokoro v1.0 through onnxruntime.

    Providers are explicit: onnxruntime-gpu would otherwise try TensorRT first
    and build an engine on the first sentence.

    Every call runs on one dedicated thread. With faster-whisper transcribing on
    another GPU at the same time, onnxruntime's CUDA provider intermittently
    failed its first run on a fresh pool thread with "CUDA failure 400: invalid
    resource handle" (cudaEventRecord), which happens on every barge-in.
    """

    def __init__(self, model_path: str, voices_path: str, lang: str = "en-us", device: str = "cpu"):
        self.name = "kokoro-v1.0"
        self._model_path = model_path
        self._voices_path = voices_path
        self._lang = lang
        self._device = device
        self._providers = onnx_providers(device)
        self._kokoro: Any = None
        self._voices: list[str] = []
        self._lock = asyncio.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kokoro")

    def load(self) -> None:
        import onnxruntime
        from kokoro_onnx import Kokoro

        for path in (self._model_path, self._voices_path):
            if not Path(path).is_file():
                raise FileNotFoundError(f"Kokoro file not found: {path}")
        session = onnxruntime.InferenceSession(self._model_path, providers=self._providers)
        # onnxruntime falls back to the CPU without a word when CUDA is missing (for
        # example the CPU-only wheel shadowing onnxruntime-gpu); refuse that instead.
        if self._device.startswith("cuda") and "CUDAExecutionProvider" not in session.get_providers():
            raise RuntimeError(
                f"Kokoro asked for {self._device} but onnxruntime has no CUDA provider "
                f"(available: {onnxruntime.get_available_providers()})"
            )
        self._kokoro = Kokoro.from_session(session, self._voices_path)
        self._voices = sorted(self._kokoro.get_voices())
        # Warm the dedicated thread so its first real sentence is not its first run.
        self._executor.submit(self._kokoro.create, "Ready.", voice=self._voices[0], lang=self._lang).result()

    def voices(self) -> list[str]:
        return sorted({*KOKORO_VOICES, *self._voices})

    def resolve_voice(self, voice: str) -> str:
        resolved = KOKORO_VOICES.get(voice, voice)
        if self._voices and resolved not in self._voices:
            raise ValueError(f"unknown voice {voice!r}")
        return resolved

    async def synthesize(self, text: str, voice: str, speed: float = 1.0) -> np.ndarray:
        if self._kokoro is None:
            raise RuntimeError("text-to-speech model is not loaded")
        resolved = self.resolve_voice(voice)
        async with self._lock:
            samples, sample_rate = await asyncio.get_running_loop().run_in_executor(
                self._executor,
                functools.partial(self._kokoro.create, text, voice=resolved, speed=speed, lang=self._lang),
            )
        return resample_to_output(np.asarray(samples, dtype=np.float32), int(sample_rate))


class OpenAICompatibleChat:
    """Streaming /chat/completions against any OpenAI-compatible server (vLLM, Ollama, ...)."""

    def __init__(self, base_url: str, model: str, api_key: str = ""):
        self.name = model
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._api_key = api_key
        self._http: ClientSession | None = None

    async def start(self) -> None:
        self._http = ClientSession(timeout=ClientTimeout(total=LLM_TIMEOUT_S))

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()
            self._http = None

    def _body(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: Any,
        temperature: float,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": temperature,
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
                for tool in tools
            ]
            body["tool_choice"] = _chat_tool_choice(tool_choice)
        return body

    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        tool_choice: Any,
        temperature: float,
        max_tokens: int | None,
    ) -> AsyncIterator[LlmDelta]:
        if self._http is None:
            raise RuntimeError("chat client is not started")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        body = self._body(messages, tools, tool_choice, temperature, max_tokens)
        pending: dict[int, ToolCall] = {}
        async with self._http.post(self._url, json=body, headers=headers) as resp:
            if resp.status >= 400:
                detail = (await resp.text())[:500]
                raise RuntimeError(f"LLM returned HTTP {resp.status}: {detail}")
            async for raw in resp.content:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                delta = LlmDelta(usage=chunk.get("usage"))
                for choice in chunk.get("choices") or []:
                    delta.finish_reason = choice.get("finish_reason") or delta.finish_reason
                    message = choice.get("delta") or {}
                    delta.text += message.get("content") or ""
                    for call in message.get("tool_calls") or []:
                        slot = pending.setdefault(
                            int(call.get("index", 0)), ToolCall(call_id="", name="", arguments="")
                        )
                        slot.call_id = call.get("id") or slot.call_id
                        function = call.get("function") or {}
                        slot.name += function.get("name") or ""
                        slot.arguments += function.get("arguments") or ""
                if delta.text or delta.usage or delta.finish_reason:
                    yield delta
        if pending:
            yield LlmDelta(tool_calls=[pending[index] for index in sorted(pending)])


def _chat_tool_choice(choice: Any) -> Any:
    """Realtime tool_choice ("auto" | "none" | "required" | {type, name}) -> chat shape."""
    if isinstance(choice, dict) and choice.get("name"):
        return {"type": "function", "function": {"name": choice["name"]}}
    return choice if choice in ("auto", "none", "required") else "auto"
