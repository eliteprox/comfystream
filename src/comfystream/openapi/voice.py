"""The ``live/voice-agent`` app's OpenAPI document.

OpenAPI covers the HTTP routes. The conversation itself is JSON events on a
WebRTC data channel or a WebSocket, which it can't describe as operations, so
the events are named schemas (``ClientEvent``, ``ServerEvent``) that the route
descriptions point to. Limits come from ``comfystream.voice.protocol``, which
the runner validates against.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from comfystream.openapi.common import (
    Schema,
    document,
    json_content,
    json_response,
    obj,
    ref,
    tagged_union,
)
from comfystream.voice import protocol

VERSION = "1.0.0"

DESCRIPTION = f"""\
A speech-in, speech-out assistant that speaks the OpenAI Realtime protocol over WebRTC or WebSocket.

1. Reserve `live/voice-agent` through Livepeer. Use the `app_url` you get as the server URL here.
2. `POST /realtime/client_secrets` with the settings you want. It returns a secret, `value`, that \
works once and expires at `expires_at`, 60 seconds later by default.
3. Start the call with that secret: `POST /realtime` with an SDP offer for WebRTC, or open a \
WebSocket on `GET /realtime`.
4. Exchange events. You send `ClientEvent` and receive `ServerEvent`, as JSON text on the \
`{protocol.EVENTS_CHANNEL}` data channel (WebRTC) or one event per text frame (WebSocket).
5. Hang up by closing the connection or with `DELETE /realtime/{{session_id}}`, then release the \
reservation.

**Audio.** WebRTC carries it on media tracks. WebSocket carries it inside events, as base64 mono \
audio in the session's formats: PCM16 little-endian at 24 kHz unless you choose G.711 at 8 kHz.

**Dialect.** Events and settings have the names of OpenAI's current Realtime API. A call set up with \
`POST /session` instead speaks the names of its retired beta, which this document doesn't list.

**Keeping a WebRTC call alive.** Its media doesn't pass through the reservation, so request \
`GET /healthz` there more often than every 30 seconds for as long as the call lasts. \
livepeer-builder's engine does this for you. A WebSocket keeps its reservation alive by itself.

**Tools run on your side.** When the model calls one, `response.done` has a `function_call` item. \
Send the result as `conversation.item.create` with a `function_call_output` item, then \
`response.create`.
"""

STRING: Schema = {"type": "string"}
NULLABLE_STRING: Schema = {"type": ["string", "null"]}
BOOLEAN: Schema = {"type": "boolean"}
INDEX: Schema = {"type": "integer", "minimum": 0}
MILLISECONDS: Schema = {"type": "integer", "minimum": 0, "description": "Milliseconds."}
AUDIO: Schema = {
    "type": "string",
    "contentEncoding": "base64",
    "minLength": 1,
    "description": "Base64 mono audio in the session's format for this direction.",
}

# Fields that place a delta inside a response.
PART_POSITION = {
    "response_id": STRING,
    "item_id": STRING,
    "output_index": INDEX,
    "content_index": INDEX,
}


def _range(kind: str, limits: tuple[float, float], description: str) -> Schema:
    return {"type": kind, "minimum": limits[0], "maximum": limits[1], "description": description}


def _schema_name(event: str) -> str:
    """``session.update`` -> ``SessionUpdateEvent``."""
    return "".join(word.capitalize() for word in event.replace(".", "_").split("_")) + "Event"


# Accepted so that clients written for OpenAI work, and without effect here.
_HINTS: dict[str, Schema] = {
    "parallel_tool_calls": {"description": "Accepted. The model decides."},
    "reasoning": {"description": "Accepted. The model doesn't reason at length."},
}
_PROMPT: Schema = {
    "type": "null",
    "description": "Stored prompts aren't supported. Send the text as `instructions`.",
}
_NO_OTHERS: Schema = {"additionalProperties": False}


def _known(properties: Mapping[str, Any], **extra: Any) -> Schema:
    """Settings: all optional, and any other name is refused."""
    return obj(properties, optional=properties, **_NO_OTHERS, **extra)


def _shared_settings() -> dict[str, Schema]:
    """Settings that a session and a single reply have in common."""
    return {
        "instructions": {"type": "string", "maxLength": protocol.MAX_INSTRUCTIONS_CHARS},
        "output_modalities": {
            "type": "array",
            "minItems": 1,
            "maxItems": 1,
            "items": {"enum": list(protocol.OUTPUT_MODALITIES)},
            "description": "`audio` speaks, and sends the words too. `text` only writes.",
        },
        "tools": {"type": "array", "maxItems": protocol.MAX_TOOLS, "items": ref("ToolSettings")},
        "tool_choice": ref("ToolChoice"),
        "max_output_tokens": {
            "oneOf": [
                _range("integer", protocol.MAX_OUTPUT_TOKENS_RANGE, "The most tokens in a reply."),
                {"const": "inf"},
            ],
            "description": "`inf` sets no limit.",
        },
        "temperature": _range(
            "number",
            protocol.TEMPERATURE_RANGE,
            "Higher is more varied. Not a setting of OpenAI's current API.",
        ),
        "prompt": _PROMPT,
        **_HINTS,
    }


def _audio_settings(voices: Sequence[str] | None) -> dict[str, Schema]:
    voice: Schema = {"type": "string", "description": "One of `voices` in `GET /status`."}
    if voices:
        voice = {"type": "string", "enum": list(voices)}
    detection = {
        "create_response": {"type": "boolean", "description": "Reply when a turn ends."},
        "interrupt_response": {
            "type": "boolean",
            "description": "Stop a reply when the caller starts speaking.",
        },
    }
    return {
        "AudioFormat": {
            "oneOf": [
                _known({"type": {"const": name}, "rate": {"const": rate}}) | {"required": ["type"]}
                for name, rate in protocol.AUDIO_FORMATS.items()
            ],
            "description": "Mono. WebRTC negotiates its own formats, so there this only says how "
            "to read a whole recording in `conversation.item.create`.",
        },
        "ServerVadSettings": _known(
            {
                "type": {"const": "server_vad"},
                "threshold": _range(
                    "number", protocol.VAD_THRESHOLD_RANGE, "Higher needs louder speech."
                ),
                "prefix_padding_ms": _range(
                    "integer",
                    protocol.VAD_PREFIX_PADDING_MS_RANGE,
                    "Audio kept from before speech began.",
                ),
                "silence_duration_ms": _range(
                    "integer", protocol.VAD_SILENCE_DURATION_MS_RANGE, "Silence that ends a turn."
                ),
                **detection,
                "idle_timeout_ms": {
                    "type": "null",
                    "description": "Not supported: the agent doesn't speak until it is spoken to.",
                },
            }
        )
        | {"required": ["type"]},
        "SemanticVadSettings": _known(
            {
                "type": {"const": "semantic_vad"},
                "eagerness": {
                    "enum": list(protocol.SEMANTIC_VAD_SILENCE_MS),
                    "description": "How long a silence ends a turn: "
                    + ", ".join(
                        f"`{name}` {ms} ms" for name, ms in protocol.SEMANTIC_VAD_SILENCE_MS.items()
                    )
                    + ". The words themselves aren't considered.",
                },
                **detection,
            }
        )
        | {"required": ["type"]},
        "AudioInputSettings": _known(
            {
                "format": ref("AudioFormat"),
                "transcription": {
                    "oneOf": [
                        _known(
                            {
                                "model": {"description": "Ignored: the speech model is fixed."},
                                "language": {
                                    "type": ["string", "null"],
                                    "pattern": f"^{protocol.LANGUAGE_PATTERN}$",
                                    "description": "The language spoken, such as `en`. Null "
                                    "detects it.",
                                },
                                **{
                                    name: {"description": "Accepted, without effect."}
                                    for name in ("languages", "prompt", "keywords", "delay")
                                },
                            }
                        ),
                        {"type": "null"},
                    ],
                    "description": "Null resets the language. Speech is always transcribed.",
                },
                "turn_detection": {
                    "oneOf": [
                        ref("ServerVadSettings"),
                        ref("SemanticVadSettings"),
                        {"type": "null"},
                    ],
                    "description": "Null turns it off: you then end each turn with "
                    "`input_audio_buffer.commit` and ask for the reply with `response.create`.",
                },
                "noise_reduction": {"description": "Accepted, without effect."},
            }
        ),
        "AudioOutputSettings": _known(
            {
                "format": ref("AudioFormat"),
                "voice": voice,
                "speed": _range("number", protocol.SPEED_RANGE, "Speaking speed; 1 is normal."),
            }
        ),
    }


def _session_schemas(voices: Sequence[str] | None) -> dict[str, Schema]:
    tool = {
        "type": {"const": "function"},
        "name": {"type": "string", "pattern": f"^{protocol.TOOL_NAME_PATTERN}$"},
        "description": STRING,
        "parameters": {"type": "object", "description": "JSON Schema of the arguments."},
    }
    number = {"type": "number"}
    server_vad = {
        "type": {"const": "server_vad"},
        "threshold": number,
        "prefix_padding_ms": INDEX,
        "silence_duration_ms": INDEX,
        "create_response": BOOLEAN,
        "interrupt_response": BOOLEAN,
    }
    semantic_vad = {
        "type": {"const": "semantic_vad"},
        "eagerness": {"enum": list(protocol.SEMANTIC_VAD_SILENCE_MS)},
        "create_response": BOOLEAN,
        "interrupt_response": BOOLEAN,
    }
    session = {
        "type": {"const": "realtime"},
        "object": {"const": "realtime.session"},
        "id": {"type": "string", "description": "The Livepeer session ID."},
        "model": STRING,
        "output_modalities": {
            "type": "array",
            "items": {"enum": list(protocol.OUTPUT_MODALITIES)},
        },
        "instructions": STRING,
        "audio": obj(
            {
                "input": obj(
                    {
                        "format": ref("AudioFormat"),
                        "noise_reduction": {"type": "null"},
                        "transcription": obj({"model": STRING, "language": NULLABLE_STRING}),
                        "turn_detection": {
                            "oneOf": [obj(server_vad), obj(semantic_vad), {"type": "null"}]
                        },
                    }
                ),
                "output": obj({"format": ref("AudioFormat"), "voice": STRING, "speed": number}),
            }
        ),
        "tools": {"type": "array", "items": ref("ToolSettings")},
        "tool_choice": ref("ToolChoice"),
        "max_output_tokens": {"oneOf": [{"type": "integer"}, {"const": "inf"}]},
        "temperature": number,
        "truncation": {"const": "disabled"},
        "tracing": {"type": "null"},
    }
    ice_server = {
        "urls": {"oneOf": [STRING, {"type": "array", "items": STRING}]},
        "username": STRING,
        "credential": STRING,
    }
    ice_servers = {
        "type": "array",
        "description": "Pass to `RTCPeerConnection`.",
        "items": obj(ice_server, optional=("username", "credential")),
    }
    expires_at = {"type": "integer", "description": "Unix seconds."}
    low, high = protocol.SECRET_TTL_RANGE
    return {
        "SessionSettings": _known(
            {
                "type": {"const": "realtime"},
                "model": {"description": "Ignored: the runner serves one model."},
                "audio": _known(
                    {"input": ref("AudioInputSettings"), "output": ref("AudioOutputSettings")}
                ),
                **_shared_settings(),
                "include": {
                    "type": ["array", "null"],
                    "maxItems": 0,
                    "description": "Transcripts carry no log probabilities.",
                },
                "tracing": {"description": "Accepted. Nothing is traced."},
                "truncation": {"description": "Accepted. The conversation is never shortened."},
            },
            description="Every field is optional and keeps its current value when left out. "
            "`session.updated` says what is in force.",
        ),
        "ResponseSettings": _known(
            {
                "audio": _known({"output": ref("AudioOutputSettings")}),
                **_shared_settings(),
                "conversation": {
                    "enum": list(protocol.CONVERSATIONS),
                    "description": "`none` keeps the reply out of the conversation. Up to "
                    f"{protocol.MAX_SIDE_RESPONSES} of those run at once, beside the "
                    "conversation's own.",
                },
                "input": {
                    "oneOf": [
                        {
                            "type": "array",
                            "maxItems": protocol.MAX_INPUT_ITEMS,
                            "items": {"oneOf": [ref("ItemInput"), ref("ItemReference")]},
                        },
                        {"type": "null"},
                    ],
                    "description": "What to answer instead of the conversation.",
                },
                "metadata": ref("Metadata"),
            },
            description="Settings for this reply only. What is left out comes from the session.",
        ),
        **_audio_settings(voices),
        "ToolSettings": obj(tool, optional=("type", "description", "parameters")),
        "ToolChoice": {
            "oneOf": [
                {"enum": list(protocol.TOOL_CHOICES)},
                obj({"type": {"const": "function"}, "name": STRING}),
            ]
        },
        "Metadata": {
            "type": ["object", "null"],
            "maxProperties": protocol.MAX_METADATA_PAIRS,
            "propertyNames": {"maxLength": protocol.MAX_METADATA_KEY_CHARS},
            "additionalProperties": {
                "type": "string",
                "maxLength": protocol.MAX_METADATA_VALUE_CHARS,
            },
            "description": "Your own labels. They come back on the reply.",
        },
        "Session": obj(session, description="The settings in force."),
        "ClientSecretRequest": obj(
            {
                "session": ref("SessionSettings"),
                "expires_after": obj(
                    {
                        "anchor": {"const": "created_at"},
                        "seconds": {
                            "type": ["integer", "null"],
                            "minimum": low,
                            "maximum": high,
                            "description": "The runner's own limit, 60 seconds by default, can "
                            "be shorter. `expires_at` says which applied.",
                        },
                    },
                    optional=("anchor", "seconds"),
                ),
            },
            optional=("session", "expires_after"),
        ),
        "ClientSecret": obj(
            {
                "value": {"type": "string", "description": "The secret. It starts one call."},
                "expires_at": expires_at,
                "session": ref("Session"),
                "ice_servers": ice_servers,
            }
        ),
        "BetaSession": obj(
            {
                "id": STRING,
                "object": {"const": "realtime.session"},
                "client_secret": obj({"value": STRING, "expires_at": expires_at}),
                "ice_servers": ice_servers,
            },
            additionalProperties=True,
            description="The settings in force, flat as in the beta, with the secret.",
        ),
    }


def _item_schemas() -> dict[str, Schema]:
    item_id = {
        "type": "string",
        "maxLength": protocol.MAX_ITEM_ID_CHARS,
        "description": "Must not be in use. The runner makes one when left out.",
    }
    call = {"call_id": STRING, "name": STRING, "arguments": {**STRING, "description": "JSON text."}}
    output = {"call_id": STRING, "output": {**STRING, "description": "Text or JSON text."}}
    stored = {
        "id": STRING,
        "object": {"const": "realtime.item"},
        "status": {"enum": ["in_progress", "completed", "incomplete"]},
    }

    def text(part: str) -> Schema:
        return obj({"type": {"const": part}, "text": STRING})

    recording = obj(
        {"type": {"const": "input_audio"}, "audio": AUDIO},
        description="A whole recording, in the session's input format.",
    )
    return {
        **{
            f"{role.capitalize()}MessageInput": obj(
                {
                    "id": item_id,
                    "type": {"const": "message"},
                    "role": {"const": role},
                    "content": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"oneOf": [text(part), recording]}
                        if role == "user"
                        else text(part),
                    },
                },
                optional=("id",),
            )
            for role, part in protocol.MESSAGE_TEXT_PARTS.items()
        },
        "MessageInput": {
            "oneOf": [
                ref(f"{role.capitalize()}MessageInput") for role in protocol.MESSAGE_TEXT_PARTS
            ]
        },
        "ItemReference": obj(
            {
                "type": {"const": "item_reference"},
                "id": {**STRING, "description": "An item of the conversation."},
            }
        ),
        "FunctionCallInput": obj(
            {"id": item_id, "type": {"const": "function_call"}, **call},
            optional=("id", "arguments"),
        ),
        "FunctionCallOutputInput": obj(
            {"id": item_id, "type": {"const": "function_call_output"}, **output}, optional=("id",)
        ),
        "ItemInput": tagged_union(
            {
                "message": "MessageInput",
                "function_call": "FunctionCallInput",
                "function_call_output": "FunctionCallOutputInput",
            }
        ),
        "ItemPart": {
            "oneOf": [
                obj(
                    {"type": {"const": "input_audio"}, "transcript": NULLABLE_STRING},
                    description="What the caller said. Null until it is transcribed.",
                ),
                obj({"type": {"const": "output_audio"}, "transcript": STRING}),
                text("input_text"),
                text("output_text"),
            ]
        },
        "ContentPart": {
            "oneOf": [
                obj({"type": {"const": "audio"}, "transcript": STRING}),
                text("text"),
            ]
        },
        "MessageItem": obj(
            {
                **stored,
                "type": {"const": "message"},
                "role": {"enum": list(protocol.MESSAGE_TEXT_PARTS)},
                "content": {"type": "array", "items": ref("ItemPart")},
            }
        ),
        "FunctionCallItem": obj({**stored, "type": {"const": "function_call"}, **call}),
        "FunctionCallOutputItem": obj(
            {**stored, "type": {"const": "function_call_output"}, **output}
        ),
        "Item": tagged_union(
            {
                "message": "MessageItem",
                "function_call": "FunctionCallItem",
                "function_call_output": "FunctionCallOutputItem",
            }
        ),
        "Response": obj(
            {
                "id": STRING,
                "object": {"const": "realtime.response"},
                "status": {
                    "enum": ["in_progress", "completed", "incomplete", "cancelled", "failed"]
                },
                "status_details": {
                    "type": ["object", "null"],
                    "description": "Why a response was cancelled or cut short (`reason`), or "
                    "failed (`error`).",
                },
                "output": {"type": "array", "items": ref("Item")},
                "conversation_id": {
                    **NULLABLE_STRING,
                    "description": "Null for a reply outside the conversation.",
                },
                "output_modalities": {
                    "type": "array",
                    "items": {"enum": list(protocol.OUTPUT_MODALITIES)},
                },
                "audio": obj({"output": obj({"format": ref("AudioFormat"), "voice": STRING})}),
                "max_output_tokens": {"oneOf": [{"type": "integer"}, {"const": "inf"}]},
                "metadata": ref("Metadata"),
                "usage": {
                    "oneOf": [
                        obj({"input_tokens": INDEX, "output_tokens": INDEX, "total_tokens": INDEX}),
                        {"type": "null"},
                    ],
                    "description": "The language model's tokens, when it reports them.",
                },
            }
        ),
    }


# type -> (description, fields, optional fields). `type` and `event_id` are added to each.
Events = Mapping[str, tuple[str, dict[str, Any], tuple[str, ...]]]

CLIENT_EVENTS: Events = {
    "session.update": (
        "Change settings. Answered by `session.updated`.",
        {"session": ref("SessionSettings")},
        (),
    ),
    "input_audio_buffer.append": (
        f"WebSocket only. Microphone audio. A frame holds at most {protocol.MAX_WS_MESSAGE_BYTES} "
        "bytes, JSON included.",
        {"audio": AUDIO},
        (),
    ),
    "input_audio_buffer.commit": (
        "End the caller's turn now. Needs at least 100 ms of audio.",
        {},
        (),
    ),
    "input_audio_buffer.clear": ("Drop the audio that isn't committed yet.", {}, ()),
    "output_audio_buffer.clear": (
        "WebRTC only. Stop the speech that is playing. On WebSocket, stop your own playback and "
        "send `conversation.item.truncate`.",
        {},
        (),
    ),
    "conversation.item.create": (
        "Add a message, a whole recording, or a tool's result.",
        {
            "item": ref("ItemInput"),
            "previous_item_id": {
                "type": ["string", "null"],
                "description": "Insert after this item. `root` inserts first; left out, last.",
            },
        },
        ("previous_item_id",),
    ),
    "conversation.item.delete": ("Remove an item.", {"item_id": STRING}, ()),
    "conversation.item.retrieve": (
        "Read an item. Answered by `conversation.item.retrieved`.",
        {"item_id": STRING},
        (),
    ),
    "conversation.item.truncate": (
        "Cut an assistant message back to what the caller heard.",
        {"item_id": STRING, "content_index": {"const": 0}, "audio_end_ms": MILLISECONDS},
        ("content_index",),
    ),
    "response.create": (
        "Ask for a reply. Refused while the conversation already has one in progress.",
        {"response": ref("ResponseSettings")},
        ("response",),
    ),
    "response.cancel": (
        "Stop a reply in progress.",
        {"response_id": {**STRING, "description": "Left out, the conversation's."}},
        ("response_id",),
    ),
}

SERVER_EVENTS: Events = {
    "session.created": ("The call is ready.", {"session": ref("Session")}, ()),
    "session.updated": ("The settings changed.", {"session": ref("Session")}, ()),
    "input_audio_buffer.speech_started": (
        "The caller started speaking. Interrupts a reply unless `interrupt_response` is off.",
        {
            "audio_start_ms": MILLISECONDS,
            "item_id": {**STRING, "description": "The item the turn becomes."},
        },
        (),
    ),
    "input_audio_buffer.speech_stopped": (
        "The caller stopped speaking.",
        {
            "audio_end_ms": MILLISECONDS,
            "item_id": {**STRING, "description": "The item the turn becomes."},
        },
        (),
    ),
    "input_audio_buffer.committed": (
        "The caller's turn became a conversation item.",
        {"previous_item_id": NULLABLE_STRING, "item_id": STRING},
        (),
    ),
    "input_audio_buffer.cleared": ("The uncommitted audio was dropped.", {}, ()),
    "conversation.item.added": (
        "An item was added. A reply's is still empty.",
        {"previous_item_id": NULLABLE_STRING, "item": ref("Item")},
        (),
    ),
    "conversation.item.done": (
        "An item is whole. A spoken turn's transcript follows on its own.",
        {"previous_item_id": NULLABLE_STRING, "item": ref("Item")},
        (),
    ),
    "conversation.item.deleted": (
        "An item was removed, by you or because the turn held no speech.",
        {"item_id": STRING},
        (),
    ),
    "conversation.item.retrieved": ("The item you asked for.", {"item": ref("Item")}, ()),
    "conversation.item.truncated": (
        "An assistant message was cut back.",
        {"item_id": STRING, "content_index": INDEX, "audio_end_ms": MILLISECONDS},
        (),
    ),
    "conversation.item.input_audio_transcription.completed": (
        "What the caller said.",
        {
            "item_id": STRING,
            "content_index": INDEX,
            "transcript": STRING,
            "usage": obj({"type": {"const": "duration"}, "seconds": {"type": "number"}}),
        },
        (),
    ),
    "conversation.item.input_audio_transcription.failed": (
        "The caller's turn couldn't be transcribed. No reply follows.",
        {
            "item_id": STRING,
            "content_index": INDEX,
            "error": obj({"type": STRING, "code": STRING, "message": STRING}),
        },
        (),
    ),
    "response.created": ("A reply started.", {"response": ref("Response")}, ()),
    "response.output_item.added": (
        "A message or tool call was added to the reply.",
        {"response_id": STRING, "output_index": INDEX, "item": ref("Item")},
        (),
    ),
    "response.output_item.done": (
        "A message or tool call is complete.",
        {"response_id": STRING, "output_index": INDEX, "item": ref("Item")},
        (),
    ),
    "response.content_part.added": (
        "A message's content started.",
        {**PART_POSITION, "part": ref("ContentPart")},
        (),
    ),
    "response.content_part.done": (
        "A message's content is complete.",
        {**PART_POSITION, "part": ref("ContentPart")},
        (),
    ),
    "response.output_audio_transcript.delta": (
        "More text of a spoken reply. Runs ahead of the audio.",
        {**PART_POSITION, "delta": STRING},
        (),
    ),
    "response.output_audio_transcript.done": (
        "The full text of a spoken reply.",
        {**PART_POSITION, "transcript": STRING},
        (),
    ),
    "response.output_audio.delta": (
        "WebSocket only. Speech to play, sent as fast as it is made.",
        {**PART_POSITION, "delta": AUDIO},
        (),
    ),
    "response.output_audio.done": ("All speech of the message was made.", PART_POSITION, ()),
    "response.output_text.delta": (
        "More text of a text reply.",
        {**PART_POSITION, "delta": STRING},
        (),
    ),
    "response.output_text.done": ("The full text reply.", {**PART_POSITION, "text": STRING}, ()),
    "response.function_call_arguments.delta": (
        "A tool call's arguments. They come in one piece.",
        {
            "response_id": STRING,
            "item_id": STRING,
            "output_index": INDEX,
            "call_id": STRING,
            "delta": {**STRING, "description": "JSON text."},
        },
        (),
    ),
    "response.function_call_arguments.done": (
        "The model called a tool.",
        {
            "response_id": STRING,
            "item_id": STRING,
            "output_index": INDEX,
            "call_id": STRING,
            "name": STRING,
            "arguments": {**STRING, "description": "JSON text."},
        },
        (),
    ),
    "response.done": (
        "The reply ended. Read `response.status`, and run any `function_call` items.",
        {"response": ref("Response")},
        (),
    ),
    "output_audio_buffer.started": (
        "WebRTC only. Speech started playing.",
        {"response_id": NULLABLE_STRING},
        (),
    ),
    "output_audio_buffer.stopped": (
        "WebRTC only. Speech finished playing.",
        {"response_id": NULLABLE_STRING},
        (),
    ),
    "output_audio_buffer.cleared": (
        "WebRTC only. Speech was cut off.",
        {"response_id": NULLABLE_STRING},
        (),
    ),
    "error": (
        "An event was refused, or a reply failed. The call stays open.",
        {
            "error": obj(
                {
                    "type": {"enum": ["invalid_request_error", "server_error"]},
                    "code": STRING,
                    "message": STRING,
                    "param": NULLABLE_STRING,
                    "event_id": {
                        "type": ["string", "null"],
                        "description": "The `event_id` you sent with the refused event.",
                    },
                }
            )
        },
        (),
    ),
}


def _event_schemas(union: str, events: Events, *, sent_by_client: bool) -> dict[str, Schema]:
    """One named schema per event, and their union."""
    event_id = (
        {**STRING, "description": "Your own ID. An `error` about this event repeats it."}
        if sent_by_client
        else STRING
    )
    schemas = {
        _schema_name(kind): obj(
            {"type": {"const": kind}, "event_id": event_id, **fields},
            optional=(*optional, "event_id") if sent_by_client else optional,
            description=description,
        )
        for kind, (description, fields, optional) in events.items()
    }
    return {union: tagged_union({kind: _schema_name(kind) for kind in events}), **schemas}


def _http_schemas() -> dict[str, Schema]:
    return {
        "Status": obj(
            {
                "app": STRING,
                "protocol": STRING,
                "transports": {"type": "array", "items": {"enum": list(protocol.TRANSPORTS)}},
                "capacity": INDEX,
                "available": INDEX,
                "engines": obj({"stt": STRING, "llm": STRING, "tts": STRING}),
                "voices": {"type": "array", "items": STRING},
                "defaults": ref("Session"),
                "sessions": {
                    "type": "array",
                    "description": "One entry per call in progress.",
                    "items": obj(
                        {
                            "session": STRING,
                            "transport": {"enum": list(protocol.TRANSPORTS)},
                            "uptime_s": {"type": "number"},
                            "audio_in_ms": INDEX,
                            "items": INDEX,
                            "responding": BOOLEAN,
                            "speaking": BOOLEAN,
                            "turns": INDEX,
                            "responses": INDEX,
                            "interruptions": INDEX,
                            "tool_calls": INDEX,
                        }
                    ),
                },
            }
        ),
        "Error": obj(
            {
                "error": obj(
                    {
                        "type": {"const": "invalid_request_error"},
                        "code": STRING,
                        "message": STRING,
                        "param": NULLABLE_STRING,
                    }
                )
            }
        ),
    }


def _errors(descriptions: Mapping[int, str]) -> dict[str, Any]:
    return {str(status): json_response(text, ref("Error")) for status, text in descriptions.items()}


def _paths() -> dict[str, Any]:
    secret = [{"client_secret": []}, {"client_secret_query": []}]
    setup_errors = _errors(
        {
            400: "A setting is invalid; `param` names it",
            409: "This reservation already has a call",
            503: "The runner is full. Release the reservation and try later",
        }
    )
    return {
        "/realtime/client_secrets": {
            "post": {
                "operationId": "create_client_secret",
                "summary": "Set up a call and get its client secret",
                "description": "Asking again for the same reservation voids the earlier secret.",
                "requestBody": {
                    "required": False,
                    "content": json_content(ref("ClientSecretRequest")),
                },
                "responses": {
                    "200": json_response("The secret and the call's settings", ref("ClientSecret")),
                    **setup_errors,
                },
            }
        },
        "/session": {
            "post": {
                "operationId": "create_beta_session",
                "deprecated": True,
                "summary": "Set up a call for a client of OpenAI's retired beta",
                "description": "Settings are flat (`voice`, `modalities`, `turn_detection`), and "
                "the call's events have the beta's names, such as `response.audio.delta`. New "
                "clients use `POST /realtime/client_secrets`.",
                "requestBody": {"required": False, "content": json_content({"type": "object"})},
                "responses": {
                    "200": json_response("The call's settings and secret", ref("BetaSession")),
                    **setup_errors,
                },
            }
        },
        "/realtime": {
            "post": {
                "operationId": "create_call",
                "summary": "Start a WebRTC call",
                "description": "Send an SDP offer with an audio track and a data channel named "
                f"`{protocol.EVENTS_CHANNEL}`. Events flow on that channel: `ClientEvent` in, "
                "`ServerEvent` out. Get a new secret after a failed attempt.",
                "security": secret,
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/sdp": {
                            "schema": {
                                "type": "string",
                                "description": f"At most {protocol.MAX_SDP_BYTES} bytes.",
                            }
                        }
                    },
                },
                "responses": {
                    "201": {
                        "description": "The SDP answer",
                        "headers": {
                            "Location": {
                                "description": "The call's path, for `DELETE`.",
                                "schema": STRING,
                            }
                        },
                        "content": {"application/sdp": {"schema": STRING}},
                    },
                    **_errors(
                        {
                            400: "The offer is invalid or has no audio",
                            401: "The secret is missing, expired or already used",
                            403: "The secret belongs to a different reservation",
                            413: "The offer is too large",
                            415: "The body isn't `application/sdp`",
                        }
                    ),
                },
            },
            "get": {
                "operationId": "connect_websocket",
                "summary": "Start a WebSocket call",
                "description": "A WebSocket upgrade. Each text frame is one event: `ClientEvent` "
                f"in, `ServerEvent` out, at most {protocol.MAX_WS_MESSAGE_BYTES} bytes. Closing the "
                "socket hangs up. Get a new secret after a failed attempt. A `model` "
                "query parameter is ignored.",
                "security": [*secret, {"client_secret_subprotocol": []}],
                "responses": {
                    "101": {"description": "The call is open"},
                    **_errors(
                        {
                            401: "The secret is missing, expired or already used",
                            403: "The secret belongs to a different reservation",
                            426: "The request isn't a WebSocket upgrade",
                        }
                    ),
                },
            },
        },
        "/realtime/{session_id}": {
            "delete": {
                "operationId": "hang_up",
                "summary": "End a call on either transport",
                "parameters": [
                    {
                        "name": "session_id",
                        "in": "path",
                        "required": True,
                        "description": "The session's `id`.",
                        "schema": STRING,
                    }
                ],
                "responses": {
                    "200": json_response(
                        "The call ended", obj({"session": STRING, "status": {"const": "ended"}})
                    ),
                    **_errors(
                        {403: "The call belongs to a different reservation", 404: "No such call"}
                    ),
                },
            }
        },
        "/status": {
            "get": {
                "operationId": "get_status",
                "summary": "Read the models, voices, default settings and free capacity",
                "responses": {"200": json_response("The runner's state", ref("Status"))},
            }
        },
        "/healthz": {
            "get": {
                "operationId": "get_health",
                "summary": "Keep a WebRTC call's reservation alive",
                "responses": {
                    "200": json_response(
                        "The runner is up",
                        obj({"ok": BOOLEAN, "app": STRING, "available": INDEX}),
                    )
                },
            }
        },
    }


def voice_document(voices: Sequence[str] | None = None) -> dict[str, Any]:
    """The app's document. ``voices`` lists what one runner offers; without it the
    document suits every runner and sends readers to ``GET /status``."""
    return document(
        title="ComfyStream voice agent",
        version=VERSION,
        description=DESCRIPTION,
        paths=_paths(),
        schemas={
            **_session_schemas(voices),
            **_item_schemas(),
            **_event_schemas("ClientEvent", CLIENT_EVENTS, sent_by_client=True),
            **_event_schemas("ServerEvent", SERVER_EVENTS, sent_by_client=False),
            **_http_schemas(),
        },
        security_schemes={
            "client_secret": {
                "type": "http",
                "scheme": "bearer",
                "description": "The `value` from `POST /realtime/client_secrets`.",
            },
            "client_secret_query": {
                "type": "apiKey",
                "in": "query",
                "name": protocol.SECRET_QUERY,
                "description": "For callers behind a proxy that drops `Authorization`, such as "
                "livepeer-builder's session proxy.",
            },
            "client_secret_subprotocol": {
                "type": "apiKey",
                "in": "header",
                "name": "Sec-WebSocket-Protocol",
                "description": "For browsers, which can't set headers on a WebSocket. Offer "
                f"`{protocol.WS_PROTOCOL}` and `{protocol.WS_SECRET_PROTOCOL}<secret>`.",
            },
        },
    )
