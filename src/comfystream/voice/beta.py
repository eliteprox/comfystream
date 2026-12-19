"""OpenAI's retired Realtime beta, for the clients that still speak it.

``POST /session`` gives a call this dialect. The conversation itself only knows the current
API (``settings``, ``agent``), so this module translates at the edge and holds every beta
name. Both ways, what it doesn't recognise passes through for the conversation to judge.
"""

from __future__ import annotations

from typing import Any

from comfystream.voice.agent import TurnPolicy
from comfystream.voice.settings import EventError

Json = dict[str, Any]

POLICY = TurnPolicy(reply_to_manual_commit=True, supersede=True, finish_cut_replies=False)

AUDIO_FORMATS = {"pcm16": "audio/pcm", "g711_ulaw": "audio/pcmu", "g711_alaw": "audio/pcma"}
_FORMAT_NAMES = {current: beta for beta, current in AUDIO_FORMATS.items()}

# Beta setting -> its path today. The first beta name for a path is the one errors give.
SETTINGS = {
    "instructions": ("instructions",),
    "voice": ("audio", "output", "voice"),
    "speed": ("audio", "output", "speed"),
    "modalities": ("output_modalities",),
    "input_audio_format": ("audio", "input", "format"),
    "output_audio_format": ("audio", "output", "format"),
    "input_audio_transcription": ("audio", "input", "transcription"),
    "turn_detection": ("audio", "input", "turn_detection"),
    "tools": ("tools",),
    "tool_choice": ("tool_choice",),
    "temperature": ("temperature",),
    "max_output_tokens": ("max_output_tokens",),
    "max_response_output_tokens": ("max_output_tokens",),
}
# A single reply has these too, under the same names in both dialects.
_REPLY_FIELDS = ("conversation", "input", "metadata")

_EVENTS = {
    "conversation.item.added": "conversation.item.created",
    "response.output_audio.delta": "response.audio.delta",
    "response.output_audio.done": "response.audio.done",
    "response.output_audio_transcript.delta": "response.audio_transcript.delta",
    "response.output_audio_transcript.done": "response.audio_transcript.done",
    "response.output_text.delta": "response.text.delta",
    "response.output_text.done": "response.text.done",
}
# The beta has no name for these; what they say is in other events.
_DROPPED = frozenset({"conversation.item.done", "response.function_call_arguments.delta"})
_PARTS = {"output_audio": "audio", "output_text": "text"}


# -- what the client sends ---------------------------------------------------


def read_settings(raw: Any) -> Any:
    """Flat beta settings -> the current shape. Names the beta didn't have are ignored."""
    if not isinstance(raw, dict):
        return raw
    out: Json = {}
    for name, path in SETTINGS.items():
        if name not in raw:
            continue
        parent = out
        for key in path[:-1]:
            parent = parent.setdefault(key, {})
        parent[path[-1]] = _read_value(name, raw[name])
    return out


def _read_value(name: str, value: Any) -> Any:
    if name == "modalities" and isinstance(value, list) and "audio" in value:
        # Speech always came with its text, which the beta spelled out.
        return ["audio", *(kind for kind in value if kind not in ("audio", "text"))]
    if name in ("input_audio_format", "output_audio_format"):
        return {"type": AUDIO_FORMATS.get(value, value) if isinstance(value, str) else value}
    if name == "input_audio_transcription" and isinstance(value, dict):
        return {"language": value.get("language")}
    if name.startswith("max_") and value is None:
        return "inf"
    return value


def _read_item(raw: Any) -> Any:
    """``text`` was a part any role could write."""
    if not isinstance(raw, dict) or not isinstance(raw.get("content"), list):
        return raw
    part_type = "output_text" if raw.get("role") == "assistant" else "input_text"
    content = [
        {**part, "type": part_type}
        if isinstance(part, dict) and part.get("type") in ("input_text", "text")
        else part
        for part in raw["content"]
    ]
    return {**raw, "content": content}


def read_event(event: Any) -> Any:
    """A beta client event -> the current one."""
    if not isinstance(event, dict):
        return event
    kind = event.get("type")
    if kind == "session.update":
        return {**event, "session": read_settings(event.get("session") or {})}
    if kind == "response.create":
        raw = event.get("response") or {}
        if not isinstance(raw, dict):
            return event
        settings = read_settings({k: v for k, v in raw.items() if k != "turn_detection"})
        if isinstance(settings.get("audio"), dict):
            settings["audio"].pop("input", None)  # a reply hears nothing
        settings.update({key: raw[key] for key in _REPLY_FIELDS if key in raw})
        if isinstance(settings.get("input"), list):
            settings["input"] = [_read_item(item) for item in settings["input"]]
        return {**event, "response": settings}
    if kind == "conversation.item.create":
        return {**event, "item": _read_item(event.get("item"))}
    return event


# -- what the runner sends ---------------------------------------------------


def write_session(session: Json) -> Json:
    audio = session["audio"]
    return {
        "id": session["id"],
        "object": session["object"],
        "model": session["model"],
        "modalities": _modalities(session),
        "instructions": session["instructions"],
        "voice": audio["output"]["voice"],
        "speed": audio["output"]["speed"],
        "input_audio_format": _FORMAT_NAMES[audio["input"]["format"]["type"]],
        "output_audio_format": _FORMAT_NAMES[audio["output"]["format"]["type"]],
        "input_audio_transcription": audio["input"]["transcription"],
        "turn_detection": audio["input"]["turn_detection"],
        "tools": session["tools"],
        "tool_choice": session["tool_choice"],
        "temperature": session["temperature"],
        "max_response_output_tokens": session["max_output_tokens"],
    }


def _modalities(owner: Json) -> list[str]:
    return ["audio", "text"] if owner["output_modalities"] == ["audio"] else ["text"]


def _write_item(item: Json) -> Json:
    if "content" not in item:
        return item
    parts = [{**part, "type": _PARTS.get(part["type"], part["type"])} for part in item["content"]]
    return {**item, "content": parts}


def _write_response(response: Json) -> Json:
    return {
        "id": response["id"],
        "object": response["object"],
        "status": response["status"],
        "status_details": response["status_details"],
        "output": [_write_item(item) for item in response["output"]],
        "voice": response["audio"]["output"]["voice"],
        "modalities": _modalities(response),
        "metadata": response["metadata"],
        "usage": response["usage"],
    }


def write_error(error: EventError) -> EventError:
    """Name the setting as the client wrote it: ``session.audio.output.voice`` -> ``voice``."""
    return EventError(error.code, error.message, _write_param(error.param))


def _write_param(param: str | None) -> str | None:
    owner, _, rest = (param or "").partition(".")
    if owner not in ("session", "response"):
        return param
    for name, path in SETTINGS.items():
        current = ".".join(path)
        if rest == current or rest.startswith((f"{current}.", f"{current}[")):
            # A format was one word, so its parts mean the whole.
            return name if name.endswith("_format") else name + rest[len(current) :]
    return rest


def write_event(event: Json) -> Json | None:
    """A current server event -> the beta one, or None for one the beta didn't have."""
    kind = event["type"]
    if kind in _DROPPED:
        return None
    out = {**event, "type": _EVENTS.get(kind, kind)}
    if "session" in event:
        out["session"] = write_session(event["session"])
    if "response" in event:
        out["response"] = _write_response(event["response"])
    if "item" in event:
        out["item"] = _write_item(event["item"])
    if kind == "error":
        out["error"] = {**event["error"], "param": _write_param(event["error"]["param"])}
    return out
