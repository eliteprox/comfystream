"""Session and response settings: what a call is set to, and how a client changes it.

The shapes are OpenAI's Realtime API. Three rules decide what happens to a setting:

- One the runner can serve is validated and applied.
- One that only tunes quality or OpenAI's own logging (``noise_reduction``, ``tracing``,
  ``truncation``, ...) is accepted, and the session keeps reporting what is in force.
- One whose absence would change what the caller gets (a stored ``prompt``, log
  probabilities, an idle timeout, MCP tools) is refused, as is a name it doesn't know.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from comfystream.voice.protocol import (
    AUDIO_FORMATS,
    CONVERSATIONS,
    LANGUAGE_PATTERN,
    MAX_INPUT_ITEMS,
    MAX_INSTRUCTIONS_CHARS,
    MAX_METADATA_KEY_CHARS,
    MAX_METADATA_PAIRS,
    MAX_METADATA_VALUE_CHARS,
    MAX_OUTPUT_TOKENS_RANGE,
    MAX_TOOLS,
    OUTPUT_MODALITIES,
    SEMANTIC_VAD_SILENCE_MS,
    SPEED_RANGE,
    TEMPERATURE_RANGE,
    TOOL_CHOICES,
    TOOL_NAME_PATTERN,
    VAD_PREFIX_PADDING_MS_RANGE,
    VAD_SILENCE_DURATION_MS_RANGE,
    VAD_THRESHOLD_RANGE,
)
from comfystream.voice.vad import TurnDetection

DEFAULT_INSTRUCTIONS = (
    "You are a helpful voice assistant. Your replies are spoken aloud, so keep them "
    "short and conversational and never use markdown, lists or emoji."
)
DEFAULT_FORMAT = "audio/pcm"


class EventError(Exception):
    """A client's event or setting was refused. ``param`` is the path to the bad field."""

    def __init__(self, code: str, message: str, param: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.param = param


def format_json(name: str) -> dict[str, Any]:
    """OpenAI gives the rate for PCM only: G.711 has one."""
    return {"type": name, "rate": AUDIO_FORMATS[name]} if name == "audio/pcm" else {"type": name}


@dataclass(frozen=True, slots=True)
class SessionConfig:
    model: str = ""
    instructions: str = DEFAULT_INSTRUCTIONS
    voice: str = "alloy"
    output_modality: str = OUTPUT_MODALITIES[0]
    input_format: str = DEFAULT_FORMAT
    output_format: str = DEFAULT_FORMAT
    turn_detection: TurnDetection | None = field(default_factory=TurnDetection)
    transcription_language: str | None = None
    tools: tuple[dict[str, Any], ...] = ()
    tool_choice: Any = "auto"
    temperature: float = 0.8
    max_output_tokens: int | None = None
    speed: float = 1.0

    def to_json(self, *, session_id: str, stt_model: str) -> dict[str, Any]:
        return {
            "type": "realtime",
            "object": "realtime.session",
            "id": session_id,
            "model": self.model,
            "output_modalities": [self.output_modality],
            "instructions": self.instructions,
            "audio": {
                "input": {
                    "format": format_json(self.input_format),
                    "noise_reduction": None,
                    "transcription": {"model": stt_model, "language": self.transcription_language},
                    "turn_detection": self.turn_detection.to_json()
                    if self.turn_detection
                    else None,
                },
                "output": {
                    "format": format_json(self.output_format),
                    "voice": self.voice,
                    "speed": self.speed,
                },
            },
            "tools": list(self.tools),
            "tool_choice": self.tool_choice,
            "max_output_tokens": self.max_output_tokens or "inf",
            "temperature": self.temperature,
            # The runner never shortens a conversation and traces nothing.
            "truncation": "disabled",
            "tracing": None,
        }


@dataclass(frozen=True, slots=True)
class ResponseRequest:
    """A ``response.create``: the settings for one reply, and where it belongs."""

    config: SessionConfig
    in_conversation: bool = True
    # The context to answer instead of the conversation, as the client sent it.
    input: tuple[Any, ...] | None = None
    metadata: dict[str, str] | None = None


def _object(raw: Any, path: str, known: frozenset[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EventError("invalid_type", f"{path} must be an object", path)
    for key in raw:
        if key not in known:
            param = f"{path}.{key}"
            raise EventError("unknown_parameter", f"Unknown parameter: '{param}'.", param)
    return raw


def _number(value: Any, path: str, limits: tuple[float, float]) -> float:
    low, high = limits
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise EventError("invalid_value", f"{path} must be a number in [{low}, {high}]", path)
    return float(value)


def _integer(value: Any, path: str, limits: tuple[int, int]) -> int:
    if isinstance(value, float) and not value.is_integer():
        raise EventError("invalid_value", f"{path} must be a whole number", path)
    return int(_number(value, path, limits))


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise EventError("invalid_value", f"{path} must be a boolean", path)
    return value


def _absent(raw: dict[str, Any], key: str, path: str, why: str) -> None:
    """Refuse a setting the runner can't honour, unless it is switched off."""
    if raw.get(key) not in (None, []):
        raise EventError("unsupported", f"{path}.{key} is not supported: {why}", f"{path}.{key}")


_TURN_DETECTION = frozenset(
    {
        "type",
        "threshold",
        "prefix_padding_ms",
        "silence_duration_ms",
        "create_response",
        "interrupt_response",
        "idle_timeout_ms",
        "eagerness",
    }
)


def _turn_detection(raw: Any, current: TurnDetection | None, path: str) -> TurnDetection | None:
    if raw is None:
        return None
    raw = _object(raw, path, _TURN_DETECTION)
    kind = raw.get("type", current.type if current else "server_vad")
    if kind not in ("server_vad", "semantic_vad"):
        raise EventError(
            "invalid_value", f"{path}.type must be server_vad or semantic_vad", f"{path}.type"
        )
    _absent(raw, "idle_timeout_ms", path, "the agent doesn't speak until it is spoken to")
    # The two kinds share no tuning, so changing kind starts from that kind's defaults.
    out = current if current is not None and current.type == kind else TurnDetection()
    if kind == "semantic_vad":
        for key in ("threshold", "prefix_padding_ms", "silence_duration_ms"):
            if key in raw:
                param = f"{path}.{key}"
                raise EventError("invalid_value", f"{param} is for server_vad only", param)
        eagerness = raw.get("eagerness", out.eagerness or "auto")
        if not isinstance(eagerness, str) or eagerness not in SEMANTIC_VAD_SILENCE_MS:
            names = ", ".join(SEMANTIC_VAD_SILENCE_MS)
            raise EventError(
                "invalid_value", f"{path}.eagerness must be one of {names}", f"{path}.eagerness"
            )
        out = replace(
            out, eagerness=eagerness, silence_duration_ms=SEMANTIC_VAD_SILENCE_MS[eagerness]
        )
    elif "eagerness" in raw:
        raise EventError(
            "invalid_value", f"{path}.eagerness is for semantic_vad only", f"{path}.eagerness"
        )
    if "threshold" in raw:
        limit = _number(raw["threshold"], f"{path}.threshold", VAD_THRESHOLD_RANGE)
        out = replace(out, threshold=limit)
    for key, limits in (
        ("prefix_padding_ms", VAD_PREFIX_PADDING_MS_RANGE),
        ("silence_duration_ms", VAD_SILENCE_DURATION_MS_RANGE),
    ):
        if key in raw:
            out = replace(out, **{key: _integer(raw[key], f"{path}.{key}", limits)})
    for key in ("create_response", "interrupt_response"):
        if key in raw:
            out = replace(out, **{key: _boolean(raw[key], f"{path}.{key}")})
    return out


def _tools(raw: Any, path: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list) or len(raw) > MAX_TOOLS:
        raise EventError("invalid_value", f"{path} must be a list of at most {MAX_TOOLS}", path)
    tools = []
    for index, tool in enumerate(raw):
        where = f"{path}[{index}]"
        if not isinstance(tool, dict) or tool.get("type", "function") != "function":
            raise EventError("invalid_value", "only function tools are supported", where)
        name = tool.get("name")
        if not isinstance(name, str) or not re.fullmatch(TOOL_NAME_PATTERN, name):
            message = f"tool name must match {TOOL_NAME_PATTERN}"
            raise EventError("invalid_value", message, f"{where}.name")
        parameters = tool.get("parameters", {"type": "object", "properties": {}})
        if not isinstance(parameters, dict):
            message = "tool parameters must be a JSON schema object"
            raise EventError("invalid_value", message, f"{where}.parameters")
        tools.append(
            {
                "type": "function",
                "name": name,
                "description": str(tool.get("description", "")),
                "parameters": parameters,
            }
        )
    return tuple(tools)


def _tool_choice(raw: Any, path: str) -> Any:
    if isinstance(raw, str) and raw in TOOL_CHOICES:
        return raw
    if isinstance(raw, dict) and raw.get("type") == "function" and isinstance(raw.get("name"), str):
        return {"type": "function", "name": raw["name"]}
    raise EventError("invalid_value", f"{path} must be auto, none, required or a function", path)


def _format(raw: Any, path: str) -> str:
    raw = _object(raw, path, frozenset({"type", "rate"}))
    name = raw.get("type")
    if not isinstance(name, str) or name not in AUDIO_FORMATS:
        names = ", ".join(AUDIO_FORMATS)
        raise EventError("invalid_value", f"{path}.type must be one of {names}", f"{path}.type")
    if raw.get("rate", AUDIO_FORMATS[name]) != AUDIO_FORMATS[name]:
        message = f"{path}.rate must be {AUDIO_FORMATS[name]} for {name}"
        raise EventError("invalid_value", message, f"{path}.rate")
    return name


def _audio_input(config: SessionConfig, raw: Any, path: str) -> SessionConfig:
    raw = _object(
        raw, path, frozenset({"format", "noise_reduction", "transcription", "turn_detection"})
    )
    if "format" in raw:
        config = replace(config, input_format=_format(raw["format"], f"{path}.format"))
    if "turn_detection" in raw:
        detection = _turn_detection(
            raw["turn_detection"], config.turn_detection, f"{path}.turn_detection"
        )
        config = replace(config, turn_detection=detection)
    if "transcription" in raw:
        config = _transcription(config, raw["transcription"], f"{path}.transcription")
    return config


def _transcription(config: SessionConfig, raw: Any, path: str) -> SessionConfig:
    """The speech model is fixed and always transcribes: the language model reads its text."""
    if raw is None:
        return replace(config, transcription_language=None)
    known = frozenset({"model", "language", "languages", "prompt", "keywords", "delay"})
    raw = _object(raw, path, known)
    if "language" not in raw:
        return config
    language = raw["language"]
    if language is not None and (
        not isinstance(language, str) or not re.fullmatch(LANGUAGE_PATTERN, language)
    ):
        message = f"{path}.language must be an ISO-639-1 code"
        raise EventError("invalid_value", message, f"{path}.language")
    return replace(config, transcription_language=language)


def _audio_output(config: SessionConfig, raw: Any, path: str, voices: list[str]) -> SessionConfig:
    raw = _object(raw, path, frozenset({"format", "voice", "speed"}))
    if "format" in raw:
        config = replace(config, output_format=_format(raw["format"], f"{path}.format"))
    if "voice" in raw:
        voice = raw["voice"]
        if not isinstance(voice, str) or (voices and voice not in voices):
            message = f"{path}.voice must be one of {', '.join(voices)}"
            raise EventError("invalid_value", message, f"{path}.voice")
        config = replace(config, voice=voice)
    if "speed" in raw:
        config = replace(config, speed=_number(raw["speed"], f"{path}.speed", SPEED_RANGE))
    return config


# Settings a session and a single reply have in common.
_SHARED = frozenset(
    {
        "audio",
        "instructions",
        "max_output_tokens",
        "output_modalities",
        "parallel_tool_calls",
        "prompt",
        "reasoning",
        "temperature",
        "tool_choice",
        "tools",
    }
)
_SESSION = _SHARED | {"type", "model", "include", "tracing", "truncation"}
_RESPONSE = _SHARED | {"conversation", "input", "metadata"}


def _shared(
    config: SessionConfig, raw: dict[str, Any], path: str, voices: list[str]
) -> SessionConfig:
    _absent(raw, "prompt", path, "send the prompt's text as instructions")
    if "instructions" in raw:
        value = raw["instructions"]
        if not isinstance(value, str) or len(value) > MAX_INSTRUCTIONS_CHARS:
            message = (
                f"instructions must be a string of at most {MAX_INSTRUCTIONS_CHARS} characters"
            )
            raise EventError("invalid_value", message, f"{path}.instructions")
        config = replace(config, instructions=value)
    if "output_modalities" in raw:
        value = raw["output_modalities"]
        if not isinstance(value, list) or len(value) != 1 or value[0] not in OUTPUT_MODALITIES:
            message = 'output_modalities must be ["audio"] or ["text"]'
            raise EventError("invalid_value", message, f"{path}.output_modalities")
        config = replace(config, output_modality=value[0])
    if "tools" in raw:
        config = replace(config, tools=_tools(raw["tools"], f"{path}.tools"))
    if "tool_choice" in raw:
        choice = _tool_choice(raw["tool_choice"], f"{path}.tool_choice")
        config = replace(config, tool_choice=choice)
    if "temperature" in raw:
        value = _number(raw["temperature"], f"{path}.temperature", TEMPERATURE_RANGE)
        config = replace(config, temperature=value)
    if "max_output_tokens" in raw:
        value = raw["max_output_tokens"]
        where = f"{path}.max_output_tokens"
        limit = None if value == "inf" else _integer(value, where, MAX_OUTPUT_TOKENS_RANGE)
        config = replace(config, max_output_tokens=limit)
    return config


def apply_session_update(
    config: SessionConfig, raw: Any, voices: list[str], *, path: str = "session"
) -> SessionConfig:
    """The settings after a ``session.update``, or after the ones a call is set up with."""
    raw = _object(raw, path, _SESSION)
    if raw.get("type", "realtime") != "realtime":
        message = "only realtime sessions are served; use /v1/audio/transcriptions to transcribe"
        raise EventError("invalid_value", message, f"{path}.type")
    _absent(raw, "include", path, "transcripts carry no log probabilities")
    config = _shared(config, raw, path, voices)
    if "audio" in raw:
        audio = _object(raw["audio"], f"{path}.audio", frozenset({"input", "output"}))
        if "input" in audio:
            config = _audio_input(config, audio["input"], f"{path}.audio.input")
        if "output" in audio:
            config = _audio_output(config, audio["output"], f"{path}.audio.output", voices)
    return config


def response_request(config: SessionConfig, raw: Any, voices: list[str]) -> ResponseRequest:
    """Read a ``response.create``. What it leaves out is taken from the session."""
    path = "response"
    raw = _object({} if raw is None else raw, path, _RESPONSE)
    config = _shared(config, raw, path, voices)
    if "audio" in raw:
        audio = _object(raw["audio"], f"{path}.audio", frozenset({"output"}))
        if "output" in audio:
            config = _audio_output(config, audio["output"], f"{path}.audio.output", voices)
    conversation = raw.get("conversation", "auto")
    if not isinstance(conversation, str) or conversation not in CONVERSATIONS:
        message = f"{path}.conversation must be auto or none"
        raise EventError("invalid_value", message, f"{path}.conversation")
    context = raw.get("input")
    if context is not None and (not isinstance(context, list) or len(context) > MAX_INPUT_ITEMS):
        message = f"{path}.input must be a list of at most {MAX_INPUT_ITEMS} items"
        raise EventError("invalid_value", message, f"{path}.input")
    return ResponseRequest(
        config=config,
        in_conversation=conversation == "auto",
        input=None if context is None else tuple(context),
        metadata=_metadata(raw.get("metadata"), f"{path}.metadata"),
    )


def _metadata(raw: Any, path: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if (
        not isinstance(raw, dict)
        or len(raw) > MAX_METADATA_PAIRS
        or any(len(key) > MAX_METADATA_KEY_CHARS for key in raw)
        or any(not isinstance(v, str) or len(v) > MAX_METADATA_VALUE_CHARS for v in raw.values())
    ):
        message = (
            f"{path} must be at most {MAX_METADATA_PAIRS} strings, with names of up to "
            f"{MAX_METADATA_KEY_CHARS} characters and values of up to {MAX_METADATA_VALUE_CHARS}"
        )
        raise EventError("invalid_value", message, path)
    return dict(raw)
