"""One realtime voice conversation: OpenAI Realtime events, either transport.

Turn loop: mic PCM -> ServerVad -> committed utterance -> SpeechToText ->
user message item -> ChatModel (streamed) -> sentence chunks -> TextToSpeech ->
audio output. Speech that starts while the agent is talking cancels the
response and flushes queued audio (barge-in).

Transports differ only in how audio moves:
- ``webrtc``: mic audio arrives on the media track (``feed_audio``) and speech
  plays on ``SpeechTrack``; ``output_audio_buffer.*`` events report playback.
- ``websocket``: mic audio arrives as ``input_audio_buffer.append`` (base64
  PCM16, 24 kHz) and speech leaves as ``response.audio.delta``. The caller plays
  it, so on barge-in it stops playback itself and sends
  ``conversation.item.truncate``.

Client events handled: session.update, input_audio_buffer.append (websocket) /
.commit / .clear, output_audio_buffer.clear (webrtc), conversation.item.create /
.delete / .retrieve / .truncate, response.create, response.cancel.

Tools are client-side, as in the OpenAI API: the response ends with
function_call items, the client runs them and answers with
conversation.item.create {type: function_call_output} plus response.create.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Callable

import numpy as np

from comfystream.voice.audio import (
    DELTA_SAMPLES,
    WIRE_RATE,
    AudioOutput,
    PcmResampler,
    PlaybackClock,
    SpeechTrack,
    decode_pcm16,
    encode_pcm16,
)
from comfystream.voice.engines import (
    OUTPUT_RATE,
    STT_RATE,
    ChatModel,
    SpeechToText,
    TextToSpeech,
    ToolCall,
    resample_pcm,
)
from comfystream.voice.protocol import (
    AUDIO_FORMATS,
    CLIENT_TEXT_PARTS,
    LANGUAGE_PATTERN,
    MAX_INSTRUCTIONS_CHARS,
    MAX_ITEM_ID_CHARS,
    MAX_OUTPUT_TOKENS_RANGE,
    MAX_TOOLS,
    MESSAGE_ROLES,
    MODALITIES,
    SPEED_RANGE,
    TEMPERATURE_RANGE,
    TOOL_CHOICES,
    TOOL_NAME_PATTERN,
    TRANSPORTS,
    VAD_PREFIX_PADDING_MS_RANGE,
    VAD_SILENCE_DURATION_MS_RANGE,
    VAD_THRESHOLD_RANGE,
)
from comfystream.voice.vad import ServerVad, TurnDetection

log = logging.getLogger("comfystream.voice.agent")

DEFAULT_INSTRUCTIONS = (
    "You are a helpful voice assistant. Your replies are spoken aloud, so keep them "
    "short and conversational and never use markdown, lists or emoji."
)
SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+|\n+")
# Long unpunctuated runs are spoken at the last comma/space past this length.
SOFT_CHUNK_CHARS = 160
# With turn_detection null the client commits; keep at most 30 s of 16 kHz audio.
MANUAL_BUFFER_SAMPLES = 30 * 16000
# Chunk lengths round down and resampling isn't sample-exact, so a caller that
# heard everything can report a playhead a few ms past what was sent.
TRUNCATE_SLACK_MS = 200


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


class EventError(Exception):
    def __init__(self, code: str, message: str, param: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.param = param


@dataclass(frozen=True, slots=True)
class SessionConfig:
    model: str = ""
    instructions: str = DEFAULT_INSTRUCTIONS
    voice: str = "alloy"
    modalities: tuple[str, ...] = MODALITIES
    turn_detection: TurnDetection | None = field(default_factory=TurnDetection)
    transcription_language: str | None = None
    tools: tuple[dict[str, Any], ...] = ()
    tool_choice: Any = "auto"
    temperature: float = 0.8
    max_output_tokens: int | None = None
    speed: float = 1.0

    def to_json(self, *, session_id: str, stt_model: str) -> dict[str, Any]:
        return {
            "id": session_id,
            "object": "realtime.session",
            "model": self.model,
            "modalities": list(self.modalities),
            "instructions": self.instructions,
            "voice": self.voice,
            "speed": self.speed,
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "input_audio_transcription": {
                "model": stt_model,
                "language": self.transcription_language,
            },
            "turn_detection": self.turn_detection.to_json() if self.turn_detection else None,
            "tools": list(self.tools),
            "tool_choice": self.tool_choice,
            "temperature": self.temperature,
            "max_response_output_tokens": self.max_output_tokens or "inf",
        }


def _number(raw: dict[str, Any], key: str, low: float, high: float) -> float:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise EventError("invalid_value", f"{key} must be a number in [{low}, {high}]", key)
    return float(value)


def _turn_detection(raw: Any, current: TurnDetection | None) -> TurnDetection | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EventError("invalid_value", "turn_detection must be an object or null", "turn_detection")
    kind = raw.get("type", "server_vad")
    if kind != "server_vad":
        raise EventError(
            "invalid_value", "turn_detection.type must be server_vad", "turn_detection.type"
        )
    base = current or TurnDetection()
    out = base
    if "threshold" in raw:
        out = replace(out, threshold=_number(raw, "threshold", *VAD_THRESHOLD_RANGE))
    for key, limits in (
        ("prefix_padding_ms", VAD_PREFIX_PADDING_MS_RANGE),
        ("silence_duration_ms", VAD_SILENCE_DURATION_MS_RANGE),
    ):
        if key in raw:
            out = replace(out, **{key: int(_number(raw, key, *limits))})
    for key in ("create_response", "interrupt_response"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise EventError("invalid_value", f"{key} must be a boolean", f"turn_detection.{key}")
            out = replace(out, **{key: raw[key]})
    return out


def _tools(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list) or len(raw) > MAX_TOOLS:
        raise EventError("invalid_value", f"tools must be a list of at most {MAX_TOOLS}", "tools")
    tools = []
    for index, tool in enumerate(raw):
        if not isinstance(tool, dict) or tool.get("type", "function") != "function":
            raise EventError("invalid_value", "only function tools are supported", f"tools[{index}]")
        name = tool.get("name")
        if not isinstance(name, str) or not re.fullmatch(TOOL_NAME_PATTERN, name):
            raise EventError("invalid_value", f"tool name must match {TOOL_NAME_PATTERN}", f"tools[{index}].name")
        parameters = tool.get("parameters", {"type": "object", "properties": {}})
        if not isinstance(parameters, dict):
            raise EventError("invalid_value", "tool parameters must be a JSON schema object", f"tools[{index}].parameters")
        tools.append(
            {
                "type": "function",
                "name": name,
                "description": str(tool.get("description", "")),
                "parameters": parameters,
            }
        )
    return tuple(tools)


def _tool_choice(raw: Any) -> Any:
    if raw in TOOL_CHOICES:
        return raw
    if isinstance(raw, dict) and raw.get("type") == "function" and isinstance(raw.get("name"), str):
        return {"type": "function", "name": raw["name"]}
    raise EventError("invalid_value", "tool_choice must be auto, none, required or a function", "tool_choice")


def apply_session_update(
    config: SessionConfig, raw: dict[str, Any], voices: list[str]
) -> SessionConfig:
    """Validate a session.update / session-mint body and return the new config."""
    if not isinstance(raw, dict):
        raise EventError("invalid_value", "session must be an object", "session")
    out = config
    if "instructions" in raw:
        value = raw["instructions"]
        if not isinstance(value, str) or len(value) > MAX_INSTRUCTIONS_CHARS:
            raise EventError("invalid_value", f"instructions must be a string of at most {MAX_INSTRUCTIONS_CHARS} characters", "instructions")
        out = replace(out, instructions=value)
    if "voice" in raw:
        value = raw["voice"]
        if not isinstance(value, str) or (voices and value not in voices):
            raise EventError("invalid_value", f"voice must be one of {voices}", "voice")
        out = replace(out, voice=value)
    if "modalities" in raw:
        value = raw["modalities"]
        if not isinstance(value, list) or not value or any(m not in MODALITIES for m in value):
            raise EventError("invalid_value", "modalities must be a non-empty subset of [audio, text]", "modalities")
        out = replace(out, modalities=tuple(dict.fromkeys(value)))
    for key in ("input_audio_format", "output_audio_format"):
        if key in raw and raw[key] not in AUDIO_FORMATS:
            raise EventError("invalid_value", f"{key} must be one of {list(AUDIO_FORMATS)}", key)
    if "turn_detection" in raw:
        out = replace(out, turn_detection=_turn_detection(raw["turn_detection"], config.turn_detection))
    if "input_audio_transcription" in raw:
        value = raw["input_audio_transcription"] or {}
        if not isinstance(value, dict):
            raise EventError("invalid_value", "input_audio_transcription must be an object", "input_audio_transcription")
        language = value.get("language")
        if language is not None and (not isinstance(language, str) or not re.fullmatch(LANGUAGE_PATTERN, language)):
            raise EventError("invalid_value", "language must be an ISO-639-1 code", "input_audio_transcription.language")
        out = replace(out, transcription_language=language)
    if "tools" in raw:
        out = replace(out, tools=_tools(raw["tools"]))
    if "tool_choice" in raw:
        out = replace(out, tool_choice=_tool_choice(raw["tool_choice"]))
    if "temperature" in raw:
        out = replace(out, temperature=_number(raw, "temperature", *TEMPERATURE_RANGE))
    if "speed" in raw:
        out = replace(out, speed=_number(raw, "speed", *SPEED_RANGE))
    if "max_response_output_tokens" in raw or "max_output_tokens" in raw:
        key = "max_response_output_tokens" if "max_response_output_tokens" in raw else "max_output_tokens"
        value = raw[key]
        if value == "inf" or value is None:
            out = replace(out, max_output_tokens=None)
        else:
            out = replace(out, max_output_tokens=int(_number(raw, key, *MAX_OUTPUT_TOKENS_RANGE)))
    return out


def _item_text(item: dict[str, Any]) -> str:
    parts = []
    for part in item.get("content") or []:
        text = part.get("text") if part.get("type") in ("input_text", "text") else part.get("transcript")
        if text:
            parts.append(str(text))
    return " ".join(parts).strip()


def chat_messages(instructions: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conversation items -> OpenAI chat messages."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": instructions}]
    for item in items:
        kind = item.get("type")
        if kind == "message":
            text = _item_text(item)
            if text:
                messages.append({"role": item.get("role", "user"), "content": text})
        elif kind == "function_call":
            call = {
                "id": item["call_id"],
                "type": "function",
                "function": {"name": item["name"], "arguments": item.get("arguments") or "{}"},
            }
            last = messages[-1]
            if last.get("role") == "assistant" and "tool_calls" in last:
                last["tool_calls"].append(call)
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        elif kind == "function_call_output":
            messages.append(
                {"role": "tool", "tool_call_id": item["call_id"], "content": str(item.get("output", ""))}
            )
    return messages


def split_sentences(buffer: str, *, final: bool) -> tuple[list[str], str]:
    """Cut speakable chunks off the front of streamed text."""
    chunks: list[str] = []
    while True:
        match = SENTENCE_END.search(buffer)
        if match is None:
            break
        chunk, buffer = buffer[: match.start()].strip(), buffer[match.end() :]
        if chunk:
            chunks.append(chunk)
    if len(buffer) > SOFT_CHUNK_CHARS:
        cut = max(buffer.rfind(",", 0, SOFT_CHUNK_CHARS), buffer.rfind(" ", 0, SOFT_CHUNK_CHARS))
        if cut > 0:
            chunks.append(buffer[: cut + 1].strip())
            buffer = buffer[cut + 1 :]
    if final and buffer.strip():
        chunks.append(buffer.strip())
        buffer = ""
    return chunks, buffer


def heard_prefix(text: str, fraction: float) -> str:
    """The part of a spoken transcript heard before playback stopped.

    Speech time is taken as proportional to characters, cut back to a word
    boundary, so the model's context never holds words the caller didn't hear.
    """
    keep = int(len(text) * fraction)
    if keep >= len(text):
        return text
    if keep <= 0:
        return ""
    if text[keep].isspace():
        return text[:keep].rstrip()
    cut = text.rfind(" ", 0, keep)
    return text[:cut].rstrip() if cut > 0 else ""


@dataclass(slots=True)
class ActiveResponse:
    response_id: str
    config: SessionConfig
    task: asyncio.Task | None = None
    output: list[dict[str, Any]] = field(default_factory=list)
    status: str = "in_progress"
    status_details: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.response_id,
            "object": "realtime.response",
            "status": self.status,
            "status_details": self.status_details,
            "output": self.output,
            "voice": self.config.voice,
            "modalities": list(self.config.modalities),
            "usage": self.usage,
        }


class RealtimeAgentSession:
    def __init__(
        self,
        *,
        session_id: str,
        config: SessionConfig,
        stt: SpeechToText,
        llm: ChatModel,
        tts: TextToSpeech,
        send: Callable[[dict[str, Any]], None],
        transport: str = "webrtc",
    ) -> None:
        if transport not in TRANSPORTS:
            raise ValueError(f"transport must be one of {TRANSPORTS}")
        self.session_id = session_id
        self.config = config
        self.stt = stt
        self.llm = llm
        self.tts = tts
        self.transport = transport
        self._send = send
        self.items: list[dict[str, Any]] = []
        self.vad = ServerVad(config.turn_detection or TurnDetection())
        self.output: AudioOutput
        self._inbound: PcmResampler | None = None
        if transport == "webrtc":
            self.output = SpeechTrack(
                on_started=lambda: self.emit("output_audio_buffer.started", response_id=self._last_response_id),
                on_stopped=lambda: self.emit("output_audio_buffer.stopped", response_id=self._last_response_id),
            )
        else:
            self.output = PlaybackClock()
            self._inbound = PcmResampler(WIRE_RATE, STT_RATE)
        # Per assistant item, each synthesized chunk's (text, ms) in order, so
        # truncate can map audio_end_ms back to the words actually sent.
        self._spoken: dict[str, list[tuple[str, int]]] = {}
        self.response: ActiveResponse | None = None
        self._last_response_id: str | None = None
        self._turns: asyncio.Lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._audio_ms = 0
        self._manual: list[np.ndarray] = []
        self._manual_samples = 0
        self._closed = False
        self.started_at = time.time()
        self.stats = {"turns": 0, "responses": 0, "interruptions": 0, "tool_calls": 0}

    @property
    def track(self) -> SpeechTrack:
        """The outbound WebRTC media track (webrtc transport only)."""
        if not isinstance(self.output, SpeechTrack):
            raise AttributeError("a websocket session has no media track")
        return self.output

    # -- events out ----------------------------------------------------------

    def emit(self, kind: str, **payload: Any) -> None:
        if self._closed:
            return
        self._send({"event_id": new_id("event"), "type": kind, **payload})

    def emit_error(self, error: EventError, client_event_id: str | None = None) -> None:
        self.emit(
            "error",
            error={
                "type": "invalid_request_error",
                "code": error.code,
                "message": error.message,
                "param": error.param,
                "event_id": client_event_id,
            },
        )

    def session_json(self) -> dict[str, Any]:
        return self.config.to_json(session_id=self.session_id, stt_model=self.stt.name)

    def start(self) -> None:
        self.emit("session.created", session=self.session_json())

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- conversation --------------------------------------------------------

    def _insert(self, item: dict[str, Any], previous_item_id: str | None) -> str | None:
        if previous_item_id == "root":
            self.items.insert(0, item)
            return None
        if previous_item_id:
            for index, existing in enumerate(self.items):
                if existing["id"] == previous_item_id:
                    self.items.insert(index + 1, item)
                    return previous_item_id
            raise EventError("item_not_found", f"previous_item_id {previous_item_id} not found", "previous_item_id")
        previous = self.items[-1]["id"] if self.items else None
        self.items.append(item)
        return previous

    def add_item(self, item: dict[str, Any], previous_item_id: str | None = None) -> None:
        previous = self._insert(item, previous_item_id)
        self.emit("conversation.item.created", previous_item_id=previous, item=item)

    def _find(self, item_id: Any) -> dict[str, Any]:
        for item in self.items:
            if item["id"] == item_id:
                return item
        raise EventError("item_not_found", f"item {item_id} not found", "item_id")

    def _client_item(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise EventError("invalid_value", "item must be an object", "item")
        kind = raw.get("type")
        item: dict[str, Any] = {
            "id": raw.get("id") or new_id("item"),
            "object": "realtime.item",
            "type": kind,
            "status": "completed",
        }
        if not isinstance(item["id"], str) or len(item["id"]) > MAX_ITEM_ID_CHARS:
            raise EventError("invalid_value", f"item.id must be a string of at most {MAX_ITEM_ID_CHARS} characters", "item.id")
        if any(existing["id"] == item["id"] for existing in self.items):
            raise EventError("duplicate_item_id", f"item {item['id']} already exists", "item.id")
        if kind == "message":
            role = raw.get("role")
            if role not in MESSAGE_ROLES:
                raise EventError("invalid_value", "role must be user, assistant or system", "item.role")
            content = raw.get("content")
            if not isinstance(content, list) or not content:
                raise EventError("invalid_value", "content must be a non-empty list", "item.content")
            parts = []
            for part in content:
                if not isinstance(part, dict) or part.get("type") not in CLIENT_TEXT_PARTS or not isinstance(part.get("text"), str):
                    raise EventError("invalid_value", "content parts must be input_text or text", "item.content")
                parts.append({"type": part["type"], "text": part["text"]})
            item.update(role=role, content=parts)
        elif kind == "function_call_output":
            if not isinstance(raw.get("call_id"), str) or not isinstance(raw.get("output"), str):
                raise EventError("invalid_value", "function_call_output needs call_id and output strings", "item")
            item.update(call_id=raw["call_id"], output=raw["output"])
        elif kind == "function_call":
            if not all(isinstance(raw.get(key), str) for key in ("call_id", "name")):
                raise EventError("invalid_value", "function_call needs call_id and name", "item")
            item.update(call_id=raw["call_id"], name=raw["name"], arguments=str(raw.get("arguments") or "{}"))
        else:
            raise EventError("invalid_value", "item.type must be message, function_call or function_call_output", "item.type")
        return item

    # -- client events -------------------------------------------------------

    async def handle_event(self, event: Any) -> None:
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            self.emit_error(EventError("invalid_event", "event must be an object with a type"))
            return
        event_id = event.get("event_id")
        try:
            await self._dispatch(event)
        except EventError as error:
            self.emit_error(error, event_id if isinstance(event_id, str) else None)

    async def _dispatch(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind == "session.update":
            self.config = apply_session_update(self.config, event.get("session") or {}, self.tts.voices())
            if self.config.turn_detection is not None:
                self.vad.config = self.config.turn_detection
            self.emit("session.updated", session=self.session_json())
        elif kind == "input_audio_buffer.append":
            if self._inbound is None:
                raise EventError("unsupported", "send audio on the WebRTC media track, not the data channel")
            try:
                pcm = decode_pcm16(event.get("audio"))
            except ValueError as exc:
                raise EventError("invalid_value", str(exc), "audio") from None
            self.feed_audio(self._inbound(pcm))
        elif kind == "input_audio_buffer.commit":
            audio = self._take_manual() if self.config.turn_detection is None else self.vad.take_buffer()
            if audio.size < 1600:
                raise EventError("input_audio_buffer_commit_empty", "buffer has less than 100 ms of audio")
            self._spawn(self._commit_turn(audio))
        elif kind == "input_audio_buffer.clear":
            self.vad.reset()
            self._take_manual()
            self.emit("input_audio_buffer.cleared")
        elif kind == "output_audio_buffer.clear":
            if self.transport != "webrtc":
                raise EventError(
                    "unsupported",
                    "output_audio_buffer.clear is WebRTC-only; stop playback on the client and send conversation.item.truncate",
                )
            self.output.clear()
            self.emit("output_audio_buffer.cleared", response_id=self._last_response_id)
        elif kind == "conversation.item.create":
            item = self._client_item(event.get("item"))
            self.add_item(item, event.get("previous_item_id"))
        elif kind == "conversation.item.delete":
            item = self._find(event.get("item_id"))
            self.items.remove(item)
            self._spoken.pop(item["id"], None)
            self.emit("conversation.item.deleted", item_id=item["id"])
        elif kind == "conversation.item.retrieve":
            self.emit("conversation.item.retrieved", item=self._find(event.get("item_id")))
        elif kind == "conversation.item.truncate":
            self._truncate(event)
        elif kind == "response.create":
            overrides = event.get("response") or {}
            config = apply_session_update(self.config, overrides, self.tts.voices())
            await self.create_response(config)
        elif kind == "response.cancel":
            if self.response is None:
                raise EventError("response_cancel_not_active", "no active response")
            await self.cancel_response("client_cancelled")
        else:
            raise EventError("invalid_event", f"unsupported event type {kind}", "type")

    def _truncate(self, event: dict[str, Any]) -> None:
        """Cut an assistant item back to the audio the caller actually heard."""
        item = self._find(event.get("item_id"))
        if item.get("type") != "message" or item.get("role") != "assistant":
            raise EventError("invalid_value", "only assistant message items can be truncated", "item_id")
        content_index = event.get("content_index", 0)
        if content_index != 0:
            raise EventError("invalid_value", "content_index must be 0", "content_index")
        end_ms = event.get("audio_end_ms")
        if isinstance(end_ms, bool) or not isinstance(end_ms, int) or end_ms < 0:
            raise EventError("invalid_value", "audio_end_ms must be a non-negative integer", "audio_end_ms")
        chunks = self._spoken.get(item["id"], [])
        spoken_ms = sum(ms for _, ms in chunks)
        if end_ms > spoken_ms + TRUNCATE_SLACK_MS:
            raise EventError(
                "invalid_value",
                f"audio_end_ms {end_ms} is past the {spoken_ms} ms of audio sent for this item",
                "audio_end_ms",
            )
        end_ms = min(end_ms, spoken_ms)
        part = item["content"][0] if item.get("content") else None
        if part is not None and part.get("type") == "audio":
            # The LLM runs ahead of TTS, so the transcript may hold text that was
            # never synthesized. Rebuild it from the chunks heard: whole ones, plus
            # a word-boundary prefix of the chunk playing at audio_end_ms.
            heard: list[tuple[str, int]] = []
            elapsed = 0
            for text, ms in chunks:
                if elapsed + ms <= end_ms:
                    heard.append((text, ms))
                    elapsed += ms
                    continue
                if end_ms > elapsed:
                    heard.append((heard_prefix(text, (end_ms - elapsed) / ms), end_ms - elapsed))
                break
            part["transcript"] = " ".join(text for text, _ in heard if text)
            self._spoken[item["id"]] = heard
        self.emit("conversation.item.truncated", item_id=item["id"], content_index=0, audio_end_ms=end_ms)

    # -- audio in ------------------------------------------------------------

    def feed_audio(self, pcm16k: np.ndarray) -> None:
        """Inbound mic audio (16 kHz int16). Turn handling only with server VAD."""
        self._audio_ms += int(pcm16k.size * 1000 / 16000)
        if self.config.turn_detection is None:
            self._manual.append(pcm16k)
            self._manual_samples += pcm16k.size
            while self._manual_samples > MANUAL_BUFFER_SAMPLES and len(self._manual) > 1:
                self._manual_samples -= self._manual.pop(0).size
            return
        for event in self.vad.feed(pcm16k):
            if event.kind == "speech_started":
                self._on_speech_started(event.audio_ms)
            elif event.audio is not None:
                self.emit("input_audio_buffer.speech_stopped", audio_end_ms=event.audio_ms, item_id=None)
                self._spawn(self._commit_turn(event.audio))

    def _take_manual(self) -> np.ndarray:
        audio = np.concatenate(self._manual) if self._manual else np.zeros(0, dtype=np.int16)
        self._manual.clear()
        self._manual_samples = 0
        return audio

    def _on_speech_started(self, audio_ms: int) -> None:
        self.emit("input_audio_buffer.speech_started", audio_start_ms=audio_ms, item_id=None)
        detection = self.config.turn_detection
        if detection is None or not detection.interrupt_response:
            return
        if self.response is not None or self.output.playing:
            self.stats["interruptions"] += 1
            self._spawn(self.cancel_response("turn_detected"))

    async def _commit_turn(self, audio: np.ndarray) -> None:
        async with self._turns:
            item = {
                "id": new_id("item"),
                "object": "realtime.item",
                "type": "message",
                "role": "user",
                "status": "completed",
                "content": [{"type": "input_audio", "transcript": None}],
            }
            previous = self.items[-1]["id"] if self.items else None
            self.emit("input_audio_buffer.committed", previous_item_id=previous, item_id=item["id"])
            self.add_item(item)
            try:
                transcript = await self.stt.transcribe(audio, self.config.transcription_language)
            except Exception as exc:
                log.exception("transcription failed session=%s", self.session_id)
                self.emit(
                    "conversation.item.input_audio_transcription.failed",
                    item_id=item["id"],
                    content_index=0,
                    error={"type": "transcription_error", "code": "stt_failed", "message": str(exc)[:200]},
                )
                return
            item["content"][0]["transcript"] = transcript
            self.emit(
                "conversation.item.input_audio_transcription.completed",
                item_id=item["id"],
                content_index=0,
                transcript=transcript,
            )
            if not transcript:
                with suppress(ValueError):
                    self.items.remove(item)
                self.emit("conversation.item.deleted", item_id=item["id"])
                return
            self.stats["turns"] += 1
            detection = self.config.turn_detection
            if detection is None or detection.create_response:
                await self.create_response(self.config)

    # -- responses -----------------------------------------------------------

    async def cancel_response(self, reason: str) -> None:
        response = self.response
        if self.output.clear() and self.transport == "webrtc":
            self.emit("output_audio_buffer.cleared", response_id=self._last_response_id)
        if response is None or response.task is None:
            return
        response.status = "cancelled"
        response.status_details = {"type": "cancelled", "reason": reason}
        response.task.cancel()
        with suppress(asyncio.CancelledError):
            await response.task

    async def create_response(self, config: SessionConfig) -> str:
        if self.response is not None:
            await self.cancel_response("superseded")
        response = ActiveResponse(response_id=new_id("resp"), config=config)
        self.response = response
        self._last_response_id = response.response_id
        self.stats["responses"] += 1
        self.emit("response.created", response=response.to_json())
        response.task = self._spawn(self._run_response(response))
        return response.response_id

    async def _run_response(self, response: ActiveResponse) -> None:
        try:
            await self._generate(response)
            if response.status == "in_progress":
                response.status = "completed"
        except asyncio.CancelledError:
            if response.status == "in_progress":
                response.status = "cancelled"
                response.status_details = {"type": "cancelled", "reason": "session_closed"}
        except Exception as exc:
            log.exception("response failed session=%s", self.session_id)
            response.status = "failed"
            response.status_details = {
                "type": "failed",
                "error": {"type": "server_error", "code": "generation_failed", "message": str(exc)[:200]},
            }
            self.emit(
                "error",
                error={"type": "server_error", "code": "generation_failed", "message": str(exc)[:200], "param": None, "event_id": None},
            )
        finally:
            for item in response.output:
                if item.get("status") == "in_progress":
                    item["status"] = "incomplete" if response.status != "completed" else "completed"
            if self.response is response:
                self.response = None
            self.emit("response.done", response=response.to_json())

    async def _generate(self, response: ActiveResponse) -> None:
        config = response.config
        audio = "audio" in config.modalities
        messages = chat_messages(config.instructions, self.items)
        tools = [] if config.tool_choice == "none" else list(config.tools)

        message: dict[str, Any] | None = None
        spoken: asyncio.Queue[str | None] = asyncio.Queue()
        speaker: asyncio.Task | None = None
        buffer = ""
        text = ""
        tool_calls: list[ToolCall] = []

        def _open_message() -> dict[str, Any]:
            item = {
                "id": new_id("item"),
                "object": "realtime.item",
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
            }
            response.output.append(item)
            self.emit("response.output_item.added", response_id=response.response_id, output_index=len(response.output) - 1, item=item)
            self.add_item(item)
            part = {"type": "audio", "transcript": ""} if audio else {"type": "text", "text": ""}
            item["content"].append(part)
            self.emit(
                "response.content_part.added",
                response_id=response.response_id,
                item_id=item["id"],
                output_index=len(response.output) - 1,
                content_index=0,
                part=dict(part),
            )
            return item

        try:
            async for delta in self.llm.stream(
                messages,
                tools=tools,
                tool_choice=config.tool_choice,
                temperature=config.temperature,
                max_tokens=config.max_output_tokens,
            ):
                if delta.usage:
                    response.usage = {
                        "input_tokens": delta.usage.get("prompt_tokens", 0),
                        "output_tokens": delta.usage.get("completion_tokens", 0),
                        "total_tokens": delta.usage.get("total_tokens", 0),
                    }
                tool_calls.extend(delta.tool_calls)
                if not delta.text:
                    continue
                if message is None:
                    message = _open_message()
                    if audio:
                        speaker = asyncio.create_task(self._speak(spoken, config, response, message))
                text += delta.text
                part = message["content"][0]
                index = response.output.index(message)
                if audio:
                    part["transcript"] = text
                    self.emit("response.audio_transcript.delta", response_id=response.response_id, item_id=message["id"], output_index=index, content_index=0, delta=delta.text)
                    chunks, buffer = split_sentences(buffer + delta.text, final=False)
                    for chunk in chunks:
                        spoken.put_nowait(chunk)
                else:
                    part["text"] = text
                    self.emit("response.text.delta", response_id=response.response_id, item_id=message["id"], output_index=index, content_index=0, delta=delta.text)

            if message is not None:
                index = response.output.index(message)
                part = message["content"][0]
                if audio:
                    chunks, buffer = split_sentences(buffer, final=True)
                    for chunk in chunks:
                        spoken.put_nowait(chunk)
                    spoken.put_nowait(None)
                    if speaker is not None:
                        await speaker
                    self.emit("response.audio.done", response_id=response.response_id, item_id=message["id"], output_index=index, content_index=0)
                    self.emit("response.audio_transcript.done", response_id=response.response_id, item_id=message["id"], output_index=index, content_index=0, transcript=text)
                else:
                    self.emit("response.text.done", response_id=response.response_id, item_id=message["id"], output_index=index, content_index=0, text=text)
                self.emit("response.content_part.done", response_id=response.response_id, item_id=message["id"], output_index=index, content_index=0, part=dict(part))
                message["status"] = "completed"
                self.emit("response.output_item.done", response_id=response.response_id, output_index=index, item=message)
        finally:
            if speaker is not None and not speaker.done():
                speaker.cancel()
                with suppress(asyncio.CancelledError):
                    await speaker

        for call in tool_calls:
            self._emit_tool_call(response, call)

    def _emit_tool_call(self, response: ActiveResponse, call: ToolCall) -> None:
        item = {
            "id": new_id("item"),
            "object": "realtime.item",
            "type": "function_call",
            "status": "completed",
            "call_id": call.call_id or new_id("call"),
            "name": call.name,
            "arguments": call.arguments or "{}",
        }
        response.output.append(item)
        index = len(response.output) - 1
        self.stats["tool_calls"] += 1
        self.emit("response.output_item.added", response_id=response.response_id, output_index=index, item=item)
        self.add_item(item)
        self.emit(
            "response.function_call_arguments.done",
            response_id=response.response_id,
            item_id=item["id"],
            output_index=index,
            call_id=item["call_id"],
            name=item["name"],
            arguments=item["arguments"],
        )
        self.emit("response.output_item.done", response_id=response.response_id, output_index=index, item=item)

    async def _speak(
        self,
        chunks: asyncio.Queue[str | None],
        config: SessionConfig,
        response: ActiveResponse,
        message: dict[str, Any],
    ) -> None:
        output_index = response.output.index(message)
        while True:
            chunk = await chunks.get()
            if chunk is None:
                return
            pcm = await self.tts.synthesize(chunk, config.voice, config.speed)
            # A barge-in may have cancelled the response while this chunk was
            # synthesizing; cancel_response sets the status before it yields, so
            # this drops the chunk instead of queueing (or sending) stale speech.
            if response.status != "in_progress":
                return
            self.output.push(pcm)
            self._spoken.setdefault(message["id"], []).append((chunk, int(pcm.size * 1000 / OUTPUT_RATE)))
            if self.transport == "websocket":
                wire = resample_pcm(pcm, OUTPUT_RATE, WIRE_RATE)
                for start in range(0, wire.size, DELTA_SAMPLES):
                    self.emit(
                        "response.audio.delta",
                        response_id=response.response_id,
                        item_id=message["id"],
                        output_index=output_index,
                        content_index=0,
                        delta=encode_pcm16(wire[start : start + DELTA_SAMPLES]),
                    )

    # -- lifecycle -----------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        return {
            "session": self.session_id,
            "transport": self.transport,
            "uptime_s": round(time.time() - self.started_at, 1),
            "audio_in_ms": self._audio_ms,
            "items": len(self.items),
            "responding": self.response is not None,
            "speaking": self.output.playing,
            **self.stats,
        }

    async def close(self) -> None:
        if self.response is not None:
            await self.cancel_response("session_closed")
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with suppress(asyncio.CancelledError, Exception):
                await task
        self.output.stop()
