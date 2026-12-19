"""One realtime voice conversation: OpenAI Realtime events, either transport.

Turn loop: mic PCM -> ServerVad -> committed utterance -> SpeechToText ->
user message item -> ChatModel (streamed) -> sentence chunks -> TextToSpeech ->
audio output. Speech that starts while the agent is talking cancels the
response and flushes queued audio (barge-in).

Transports differ only in how audio moves:
- ``webrtc``: mic audio arrives on the media track (``feed_audio``) and speech
  plays on ``SpeechTrack``; ``output_audio_buffer.*`` events report playback.
- ``websocket``: mic audio arrives as ``input_audio_buffer.append`` and speech
  leaves as ``response.output_audio.delta``, both base64 in the session's audio
  formats. The caller plays it, so on barge-in it stops playback itself and
  sends ``conversation.item.truncate``.

Client events handled: session.update, input_audio_buffer.append (websocket) /
.commit / .clear, output_audio_buffer.clear (webrtc), conversation.item.create /
.delete / .retrieve / .truncate, response.create, response.cancel.

Tools are client-side, as in the OpenAI API: the response ends with
function_call items, the client runs them and answers with
conversation.item.create {type: function_call_output} plus response.create.

``settings`` reads what clients set. ``beta`` translates for clients of OpenAI's
retired beta, which differs in names and in the ``TurnPolicy`` below.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from comfystream.voice.audio import (
    DELTAS_PER_S,
    AudioOutput,
    PcmResampler,
    PlaybackClock,
    SpeechTrack,
    decode_audio,
    encode_audio,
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
    MAX_ITEM_ID_CHARS,
    MAX_SIDE_RESPONSES,
    MESSAGE_TEXT_PARTS,
    TRANSPORTS,
)
from comfystream.voice.settings import (
    EventError,
    ResponseRequest,
    SessionConfig,
    apply_session_update,
    format_json,
    response_request,
)
from comfystream.voice.vad import ServerVad, TurnDetection

log = logging.getLogger("comfystream.voice.agent")

SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+|\n+")
# Long unpunctuated runs are spoken at the last comma/space past this length.
SOFT_CHUNK_CHARS = 160
# With turn_detection null the client commits; keep at most 5 minutes of audio.
MANUAL_BUFFER_SAMPLES = 300 * STT_RATE
MIN_COMMIT_SAMPLES = STT_RATE // 10
# Chunk lengths round down and resampling isn't sample-exact, so a caller that
# heard everything can report a playhead a few ms past what was sent.
TRUNCATE_SLACK_MS = 200


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _item_text(item: dict[str, Any]) -> str:
    parts = (part.get("text") or part.get("transcript") for part in item.get("content") or [])
    return " ".join(str(text) for text in parts if text).strip()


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


@dataclass(frozen=True, slots=True)
class TurnPolicy:
    """What OpenAI's API leaves to the client and its retired beta clients here rely on."""

    # A committed turn is answered even with turn detection off.
    reply_to_manual_commit: bool = False
    # ``response.create`` replaces a reply in progress, instead of being refused.
    supersede: bool = False
    # A reply cut short still sends the ``.done`` events of what it had opened.
    finish_cut_replies: bool = True


@dataclass(slots=True)
class ActiveResponse:
    response_id: str
    request: ResponseRequest
    # The items it answers, as they were when it was asked for.
    context: list[dict[str, Any]]
    conversation_id: str | None
    task: asyncio.Task | None = None
    output: list[dict[str, Any]] = field(default_factory=list)
    status: str = "in_progress"
    status_details: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None

    @property
    def config(self) -> SessionConfig:
        return self.request.config

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.response_id,
            "object": "realtime.response",
            "status": self.status,
            "status_details": self.status_details,
            "output": self.output,
            "conversation_id": self.conversation_id,
            "output_modalities": [self.config.output_modality],
            "audio": {
                "output": {
                    "format": format_json(self.config.output_format),
                    "voice": self.config.voice,
                }
            },
            "max_output_tokens": self.config.max_output_tokens or "inf",
            "metadata": self.request.metadata,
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
        policy: TurnPolicy = TurnPolicy(),
    ) -> None:
        if transport not in TRANSPORTS:
            raise ValueError(f"transport must be one of {TRANSPORTS}")
        self.session_id = session_id
        self.conversation_id = new_id("conv")
        self.config = config
        self.stt = stt
        self.llm = llm
        self.tts = tts
        self.transport = transport
        self.policy = policy
        self._send = send
        self.items: list[dict[str, Any]] = []
        self.vad = ServerVad(config.turn_detection or TurnDetection())
        self.output: AudioOutput
        if transport == "webrtc":
            self.output = SpeechTrack(
                on_started=lambda: self.emit("output_audio_buffer.started", response_id=self._speaking_for),
                on_stopped=lambda: self.emit("output_audio_buffer.stopped", response_id=self._speaking_for),
            )
        else:
            self.output = PlaybackClock()
        self._inbound = PcmResampler(AUDIO_FORMATS[config.input_format], STT_RATE)
        # Per assistant item, each synthesized chunk's (text, ms) in order, so
        # truncate can map audio_end_ms back to the words actually sent.
        self._spoken: dict[str, list[tuple[str, int]]] = {}
        # The conversation's reply in progress, and the ones outside it by id.
        self.response: ActiveResponse | None = None
        self._side: dict[str, ActiveResponse] = {}
        # The reply whose speech was queued last, which output_audio_buffer events name.
        self._speaking_for: str | None = None
        # The item the speech being heard will become.
        self._speech_item_id: str | None = None
        # Transcriptions under way by item, one at a time.
        self._hearing: dict[str, asyncio.Task] = {}
        self._stt_turn = asyncio.Lock()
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
        """Add an item. One that is already whole is also done."""
        previous = self._insert(item, previous_item_id)
        self.emit("conversation.item.added", previous_item_id=previous, item=item)
        if item["status"] != "in_progress":
            self._item_done(item)

    def _item_done(self, item: dict[str, Any]) -> None:
        for index, existing in enumerate(self.items):
            if existing is item:
                previous = self.items[index - 1]["id"] if index else None
                self.emit("conversation.item.done", previous_item_id=previous, item=item)
                return

    def _find(self, item_id: Any, param: str = "item_id") -> dict[str, Any]:
        for item in self.items:
            if item["id"] == item_id:
                return item
        raise EventError("item_not_found", f"item {item_id} not found", param)

    def _client_item(self, raw: Any, path: str = "item") -> tuple[dict[str, Any], list[np.ndarray]]:
        """An item a client wrote, and the recordings in it (one for each ``input_audio`` part)."""
        if not isinstance(raw, dict):
            raise EventError("invalid_type", f"{path} must be an object", path)
        kind = raw.get("type")
        clips: list[np.ndarray] = []
        item: dict[str, Any] = {
            "id": raw.get("id") or new_id("item"),
            "object": "realtime.item",
            "type": kind,
            "status": "completed",
        }
        if not isinstance(item["id"], str) or len(item["id"]) > MAX_ITEM_ID_CHARS:
            raise EventError("invalid_value", f"{path}.id must be a string of at most {MAX_ITEM_ID_CHARS} characters", f"{path}.id")
        if kind == "message":
            role = raw.get("role")
            if not isinstance(role, str) or role not in MESSAGE_TEXT_PARTS:
                raise EventError("invalid_value", "role must be user, assistant or system", f"{path}.role")
            content = raw.get("content")
            if not isinstance(content, list) or not content:
                raise EventError("invalid_value", "content must be a non-empty list", f"{path}.content")
            parts = []
            for index, part in enumerate(content):
                where = f"{path}.content[{index}]"
                if not isinstance(part, dict):
                    raise EventError("invalid_type", f"{where} must be an object", where)
                if role == "user" and part.get("type") == "input_audio":
                    clips.append(self._recording(part.get("audio"), f"{where}.audio"))
                    parts.append({"type": "input_audio", "transcript": None})
                    continue
                text_part = MESSAGE_TEXT_PARTS[role]
                if part.get("type") != text_part:
                    kinds = f"{text_part} or input_audio" if role == "user" else text_part
                    raise EventError("invalid_value", f"a {role} message holds {kinds}", f"{where}.type")
                if not isinstance(part.get("text"), str):
                    raise EventError("invalid_type", f"{where}.text must be a string", f"{where}.text")
                parts.append({"type": text_part, "text": part["text"]})
            item.update(role=role, content=parts)
        elif kind == "function_call_output":
            if not isinstance(raw.get("call_id"), str) or not isinstance(raw.get("output"), str):
                raise EventError("invalid_value", "function_call_output needs call_id and output strings", path)
            item.update(call_id=raw["call_id"], output=raw["output"])
        elif kind == "function_call":
            if not all(isinstance(raw.get(key), str) for key in ("call_id", "name")):
                raise EventError("invalid_value", "function_call needs call_id and name", path)
            item.update(call_id=raw["call_id"], name=raw["name"], arguments=str(raw.get("arguments") or "{}"))
        else:
            raise EventError("invalid_value", "type must be message, function_call or function_call_output", f"{path}.type")
        return item, clips

    def _recording(self, audio: Any, path: str) -> np.ndarray:
        """A whole recording in the session's input format -> 16 kHz."""
        name = self.config.input_format
        try:
            samples = decode_audio(audio, name)
        except ValueError as exc:
            raise EventError("invalid_value", str(exc), path) from None
        return resample_pcm(samples, AUDIO_FORMATS[name], STT_RATE)

    def _context(self, given: tuple[Any, ...]) -> list[dict[str, Any]]:
        """The items of a ``response.create``'s ``input``: new ones, or references to the conversation's."""
        context = []
        recordings = []
        for index, raw in enumerate(given):
            path = f"response.input[{index}]"
            if isinstance(raw, dict) and raw.get("type") == "item_reference":
                context.append(self._find(raw.get("id"), f"{path}.id"))
                continue
            item, clips = self._client_item(raw, path)
            context.append(item)
            if clips:
                recordings.append((item, clips))
        for item, clips in recordings:  # only once the whole input is known to be good
            self._hear(item, clips)
        return context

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
            self._update(apply_session_update(self.config, event.get("session"), self.tts.voices()))
            self.emit("session.updated", session=self.session_json())
        elif kind == "input_audio_buffer.append":
            if self.transport != "websocket":
                raise EventError("unsupported", "send audio on the WebRTC media track, not the data channel")
            try:
                pcm = decode_audio(event.get("audio"), self.config.input_format)
            except ValueError as exc:
                raise EventError("invalid_value", str(exc), "audio") from None
            self.feed_audio(self._inbound(pcm))
        elif kind == "input_audio_buffer.commit":
            audio = self._take_manual() if self.config.turn_detection is None else self.vad.take_buffer()
            if audio.size < MIN_COMMIT_SAMPLES:
                raise EventError("input_audio_buffer_commit_empty", "buffer has less than 100 ms of audio")
            self._commit_turn(audio, reply=self.policy.reply_to_manual_commit)
        elif kind == "input_audio_buffer.clear":
            self.vad.reset()
            self._take_manual()
            self._speech_item_id = None
            self.emit("input_audio_buffer.cleared")
        elif kind == "output_audio_buffer.clear":
            if self.transport != "webrtc":
                raise EventError(
                    "unsupported",
                    "output_audio_buffer.clear is WebRTC-only; stop playback on the client and send conversation.item.truncate",
                )
            self.output.clear()
            if self._speaking_for is not None:  # else nothing was ever spoken
                self.emit("output_audio_buffer.cleared", response_id=self._speaking_for)
        elif kind == "conversation.item.create":
            item, clips = self._client_item(event.get("item"))
            if any(existing["id"] == item["id"] for existing in self.items):
                raise EventError("duplicate_item_id", f"item {item['id']} already exists", "item.id")
            self.add_item(item, event.get("previous_item_id"))
            if clips:
                self._hear(item, clips)
        elif kind == "conversation.item.delete":
            item = self._find(event.get("item_id"))
            self._drop(item)
        elif kind == "conversation.item.retrieve":
            self.emit("conversation.item.retrieved", item=self._find(event.get("item_id")))
        elif kind == "conversation.item.truncate":
            self._truncate(event)
        elif kind == "response.create":
            request = response_request(self.config, event.get("response"), self.tts.voices())
            if self.response is not None and request.in_conversation and self.policy.supersede:
                await self._cancel(self.response, "superseded")
            self._respond(request)
        elif kind == "response.cancel":
            await self._cancel(self._cancellable(event.get("response_id")), "client_cancelled")
        else:
            raise EventError("invalid_value", f"unsupported event type {kind}", "type")

    def _update(self, config: SessionConfig) -> None:
        if config.input_format != self.config.input_format:
            self._inbound = PcmResampler(AUDIO_FORMATS[config.input_format], STT_RATE)
        self.config = config
        if config.turn_detection is not None:
            self.vad.config = config.turn_detection

    def _drop(self, item: dict[str, Any]) -> None:
        self.items = [existing for existing in self.items if existing is not item]
        self._spoken.pop(item["id"], None)
        self.emit("conversation.item.deleted", item_id=item["id"])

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
        if part is not None and part.get("type") == "output_audio":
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
        """Inbound mic audio (16 kHz int16). Turn handling only with turn detection on."""
        self._audio_ms += int(pcm16k.size * 1000 / STT_RATE)
        detection = self.config.turn_detection
        if detection is None:
            self._manual.append(pcm16k)
            self._manual_samples += pcm16k.size
            while self._manual_samples > MANUAL_BUFFER_SAMPLES and len(self._manual) > 1:
                self._manual_samples -= self._manual.pop(0).size
            return
        for event in self.vad.feed(pcm16k):
            if event.kind == "speech_started":
                self._on_speech_started(event.audio_ms, detection)
            elif event.audio is not None:
                self.emit("input_audio_buffer.speech_stopped", audio_end_ms=event.audio_ms, item_id=self._speech_item_id)
                self._commit_turn(event.audio, reply=detection.create_response)

    def _take_manual(self) -> np.ndarray:
        audio = np.concatenate(self._manual) if self._manual else np.zeros(0, dtype=np.int16)
        self._manual.clear()
        self._manual_samples = 0
        return audio

    def _on_speech_started(self, audio_ms: int, detection: TurnDetection) -> None:
        self._speech_item_id = new_id("item")
        self.emit("input_audio_buffer.speech_started", audio_start_ms=audio_ms, item_id=self._speech_item_id)
        if not detection.interrupt_response:
            return
        if self.response is not None or self.output.playing:
            self.stats["interruptions"] += 1
            self._spawn(self._interrupt())

    def _commit_turn(self, audio: np.ndarray, *, reply: bool) -> None:
        """The buffered speech becomes a user message, transcribed in the background."""
        item = {
            "id": self._speech_item_id or new_id("item"),
            "object": "realtime.item",
            "type": "message",
            "role": "user",
            "status": "completed",
            "content": [{"type": "input_audio", "transcript": None}],
        }
        self._speech_item_id = None
        previous = self.items[-1]["id"] if self.items else None
        self.emit("input_audio_buffer.committed", previous_item_id=previous, item_id=item["id"])
        self.add_item(item)
        self._spawn(self._take_turn(item, self._hear(item, [audio]), reply=reply))

    async def _take_turn(self, item: dict[str, Any], hearing: asyncio.Task, *, reply: bool) -> None:
        """Once a turn is transcribed: drop it if it held no words, else answer it."""
        if not await hearing:
            return
        if not _item_text(item):
            self._drop(item)
            return
        self.stats["turns"] += 1
        if not reply:
            return
        detection = self.config.turn_detection
        if self.response is not None and (
            self.policy.supersede or (detection is not None and detection.interrupt_response)
        ):
            # A reply to the caller's previous words, started while these were being transcribed.
            await self._cancel(self.response, "turn_detected")
        try:
            self._respond(ResponseRequest(self.config))
        except EventError as error:
            self.emit_error(error)

    def _hear(self, item: dict[str, Any], clips: list[np.ndarray]) -> asyncio.Task:
        """Transcribe an item's recordings. Replies that read the item wait for it."""
        task = self._spawn(self._transcribe(item, clips))
        self._hearing[item["id"]] = task
        task.add_done_callback(lambda _: self._hearing.pop(item["id"], None))
        return task

    async def _transcribe(self, item: dict[str, Any], clips: list[np.ndarray]) -> bool:
        """Fill in the transcripts. Returns whether every recording could be transcribed."""
        heard = True
        recorded = [i for i, part in enumerate(item["content"]) if part["type"] == "input_audio"]
        async with self._stt_turn:
            for content_index, audio in zip(recorded, clips, strict=True):
                try:
                    transcript = await self.stt.transcribe(audio, self.config.transcription_language)
                except Exception as exc:
                    log.exception("transcription failed session=%s", self.session_id)
                    self.emit(
                        "conversation.item.input_audio_transcription.failed",
                        item_id=item["id"],
                        content_index=content_index,
                        error={"type": "transcription_error", "code": "stt_failed", "message": str(exc)[:200]},
                    )
                    heard = False
                    continue
                item["content"][content_index]["transcript"] = transcript
                self.emit(
                    "conversation.item.input_audio_transcription.completed",
                    item_id=item["id"],
                    content_index=content_index,
                    transcript=transcript,
                    usage={"type": "duration", "seconds": round(audio.size / STT_RATE, 3)},
                )
        return heard

    # -- responses -----------------------------------------------------------

    def _cancellable(self, response_id: Any) -> ActiveResponse:
        """The reply a ``response.cancel`` names, or the conversation's when it names none."""
        active = self.response
        if response_id is not None and (active is None or active.response_id != response_id):
            active = self._side.get(response_id) if isinstance(response_id, str) else None
        if active is None:
            raise EventError("response_cancel_not_active", "no active response")
        return active

    async def _interrupt(self) -> None:
        """The caller spoke over the agent: silence it, and stop the reply if it is still being made."""
        if self.response is not None:
            await self._cancel(self.response, "turn_detected")
        else:
            self._silence()

    def _silence(self) -> None:
        if self.output.clear() and self.transport == "webrtc":
            self.emit("output_audio_buffer.cleared", response_id=self._speaking_for)

    async def _cancel(self, response: ActiveResponse, reason: str) -> None:
        if response is self.response:
            self._silence()
        if response.task is None:
            return
        if response.status == "in_progress":
            response.status = "cancelled"
            response.status_details = {"type": "cancelled", "reason": reason}
            # A task cancelled before its first step never runs, so it would never report its end.
            await asyncio.sleep(0)
            response.task.cancel()
        with suppress(asyncio.CancelledError):
            await response.task

    def _respond(self, request: ResponseRequest) -> None:
        """Start a reply. Only one at a time belongs to the conversation."""
        if request.in_conversation:
            if self.response is not None:
                raise EventError(
                    "conversation_already_has_active_response",
                    f"Conversation already has an active response in progress: {self.response.response_id}. "
                    "Wait until the response is finished before creating a new one.",
                )
        elif len(self._side) >= MAX_SIDE_RESPONSES:
            raise EventError(
                "too_many_responses", f"at most {MAX_SIDE_RESPONSES} responses run outside the conversation at once"
            )
        response = ActiveResponse(
            response_id=new_id("resp"),
            request=request,
            context=list(self.items) if request.input is None else self._context(request.input),
            conversation_id=self.conversation_id if request.in_conversation else None,
        )
        if request.in_conversation:
            self.response = response
        else:
            self._side[response.response_id] = response
        self.stats["responses"] += 1
        self.emit("response.created", response=response.to_json())
        response.task = self._spawn(self._run_response(response))

    async def _run_response(self, response: ActiveResponse) -> None:
        try:
            await self._generate(response)
            if response.status == "in_progress":
                response.status = "completed"
        except asyncio.CancelledError:
            if response.status == "in_progress":
                response.status = "cancelled"
                response.status_details = {"type": "cancelled", "reason": "client_cancelled"}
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
                if item["status"] == "in_progress":
                    item["status"] = "incomplete"
                    if self.policy.finish_cut_replies:
                        self._close_message(response, item)
            if self.response is response:
                self.response = None
            self._side.pop(response.response_id, None)
            self.emit("response.done", response=response.to_json())

    async def _generate(self, response: ActiveResponse) -> None:
        pending = [self._hearing[item["id"]] for item in response.context if item["id"] in self._hearing]
        if pending:
            await asyncio.wait(pending)
        config = response.config
        audio = config.output_modality == "audio"
        messages = chat_messages(config.instructions, response.context)
        tools = [] if config.tool_choice == "none" else list(config.tools)

        message: dict[str, Any] | None = None
        spoken: asyncio.Queue[str | None] = asyncio.Queue()
        speaker: asyncio.Task | None = None
        buffer = ""
        tool_calls: list[ToolCall] = []
        status = "completed"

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
                if delta.finish_reason == "length":
                    status = "incomplete"
                tool_calls.extend(delta.tool_calls)
                if not delta.text:
                    continue
                if message is None:
                    message = self._open_message(response)
                    if audio:
                        speaker = asyncio.create_task(self._speak(spoken, response, message))
                self._write(response, message, delta.text)
                if audio:
                    chunks, buffer = split_sentences(buffer + delta.text, final=False)
                    for chunk in chunks:
                        spoken.put_nowait(chunk)

            if speaker is not None:
                chunks, buffer = split_sentences(buffer, final=True)
                for chunk in chunks:
                    spoken.put_nowait(chunk)
                spoken.put_nowait(None)
                await speaker
            if message is not None:
                message["status"] = status
                self._close_message(response, message)
        finally:
            if speaker is not None and not speaker.done():
                speaker.cancel()
                with suppress(asyncio.CancelledError):
                    await speaker

        for call in tool_calls:
            self._emit_tool_call(response, call, status)
        if status == "incomplete":
            response.status = status
            response.status_details = {"type": status, "reason": "max_output_tokens"}

    def _add_output(self, response: ActiveResponse, item: dict[str, Any]) -> None:
        response.output.append(item)
        self.emit("response.output_item.added", response_id=response.response_id, output_index=len(response.output) - 1, item=item)
        if response.request.in_conversation:
            self.add_item(item)

    def _finish_output(self, response: ActiveResponse, item: dict[str, Any]) -> None:
        if response.request.in_conversation:
            self._item_done(item)
        self.emit("response.output_item.done", response_id=response.response_id, output_index=response.output.index(item), item=item)

    def _position(self, response: ActiveResponse, message: dict[str, Any]) -> dict[str, Any]:
        """Where a message's one content part sits, as its events say it."""
        return {
            "response_id": response.response_id,
            "item_id": message["id"],
            "output_index": response.output.index(message),
            "content_index": 0,
        }

    def _open_message(self, response: ActiveResponse) -> dict[str, Any]:
        item = {
            "id": new_id("item"),
            "object": "realtime.item",
            "type": "message",
            "role": "assistant",
            "status": "in_progress",
            "content": [],
        }
        self._add_output(response, item)
        if response.config.output_modality == "audio":
            item["content"].append({"type": "output_audio", "transcript": ""})
            part = {"type": "audio", "transcript": ""}
        else:
            item["content"].append({"type": "output_text", "text": ""})
            part = {"type": "text", "text": ""}
        self.emit("response.content_part.added", **self._position(response, item), part=part)
        return item

    def _write(self, response: ActiveResponse, message: dict[str, Any], text: str) -> None:
        part = message["content"][0]
        if part["type"] == "output_audio":
            part["transcript"] += text
            self.emit("response.output_audio_transcript.delta", **self._position(response, message), delta=text)
        else:
            part["text"] += text
            self.emit("response.output_text.delta", **self._position(response, message), delta=text)

    def _close_message(self, response: ActiveResponse, message: dict[str, Any]) -> None:
        """Send the ``.done`` events of a message that won't change again."""
        where = self._position(response, message)
        part = message["content"][0]
        if part["type"] == "output_audio":
            text = part["transcript"]
            self.emit("response.output_audio.done", **where)
            self.emit("response.output_audio_transcript.done", **where, transcript=text)
            self.emit("response.content_part.done", **where, part={"type": "audio", "transcript": text})
        else:
            text = part["text"]
            self.emit("response.output_text.done", **where, text=text)
            self.emit("response.content_part.done", **where, part={"type": "text", "text": text})
        self._finish_output(response, message)

    def _emit_tool_call(self, response: ActiveResponse, call: ToolCall, status: str) -> None:
        item = {
            "id": new_id("item"),
            "object": "realtime.item",
            "type": "function_call",
            "status": "in_progress",
            "call_id": call.call_id or new_id("call"),
            "name": call.name,
            "arguments": "",
        }
        self.stats["tool_calls"] += 1
        self._add_output(response, item)
        # The model's server hands a call over whole, so its arguments come in one piece.
        item["arguments"] = call.arguments or "{}"
        where = {
            "response_id": response.response_id,
            "item_id": item["id"],
            "output_index": response.output.index(item),
            "call_id": item["call_id"],
        }
        self.emit("response.function_call_arguments.delta", **where, delta=item["arguments"])
        self.emit("response.function_call_arguments.done", **where, name=item["name"], arguments=item["arguments"])
        item["status"] = status
        self._finish_output(response, item)

    async def _speak(
        self,
        chunks: asyncio.Queue[str | None],
        response: ActiveResponse,
        message: dict[str, Any],
    ) -> None:
        config = response.config
        rate = AUDIO_FORMATS[config.output_format]
        step = rate // DELTAS_PER_S
        where = self._position(response, message)
        while True:
            chunk = await chunks.get()
            if chunk is None:
                return
            pcm = await self.tts.synthesize(chunk, config.voice, config.speed)
            # A barge-in may have cancelled the response while this chunk was
            # synthesizing; _cancel sets the status before it yields, so
            # this drops the chunk instead of queueing (or sending) stale speech.
            if response.status != "in_progress":
                return
            self._speaking_for = response.response_id
            self.output.push(pcm)
            if response.request.in_conversation:
                self._spoken.setdefault(message["id"], []).append((chunk, int(pcm.size * 1000 / OUTPUT_RATE)))
            if self.transport == "websocket":
                wire = resample_pcm(pcm, OUTPUT_RATE, rate)
                for start in range(0, wire.size, step):
                    self.emit(
                        "response.output_audio.delta",
                        **where,
                        delta=encode_audio(wire[start : start + step], config.output_format),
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
            await self._cancel(self.response, "client_cancelled")
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with suppress(asyncio.CancelledError, Exception):
                await task
        self.output.stop()
