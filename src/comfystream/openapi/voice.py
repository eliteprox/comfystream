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
2. `POST /session` with the settings you want. It returns a `client_secret` that works once and \
expires at `expires_at`, 60 seconds later by default.
3. Start the call with that secret: `POST /realtime` with an SDP offer for WebRTC, or open a \
WebSocket on `GET /realtime`.
4. Exchange events. You send `ClientEvent` and receive `ServerEvent`, as JSON text on the \
`{protocol.EVENTS_CHANNEL}` data channel (WebRTC) or one event per text frame (WebSocket).
5. Hang up by closing the connection or with `DELETE /realtime/{{session_id}}`, then release the \
reservation.

**Audio.** WebRTC carries it on media tracks. WebSocket carries it inside events, as base64 PCM16, \
24 kHz, mono, little-endian.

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
PCM16: Schema = {
    "type": "string",
    "contentEncoding": "base64",
    "minLength": 1,
    "description": "Base64 PCM16, 24 kHz, mono, little-endian.",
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


def _session_settings(voices: Sequence[str] | None) -> Schema:
    voice: Schema = {"type": "string", "description": "One of `voices` in `GET /status`."}
    if voices:
        voice = {"type": "string", "enum": list(voices)}
    tokens = {
        "oneOf": [
            _range("integer", protocol.MAX_OUTPUT_TOKENS_RANGE, "The most tokens in one reply."),
            {"const": "inf"},
            {"type": "null"},
        ],
        "description": "`inf` or null sets no limit.",
    }
    properties = {
        "instructions": {"type": "string", "maxLength": protocol.MAX_INSTRUCTIONS_CHARS},
        "voice": voice,
        "modalities": {
            "type": "array",
            "minItems": 1,
            "items": {"enum": list(protocol.MODALITIES)},
            "description": "Leave out `audio` for text replies.",
        },
        "input_audio_format": {"enum": list(protocol.AUDIO_FORMATS)},
        "output_audio_format": {"enum": list(protocol.AUDIO_FORMATS)},
        "input_audio_transcription": {
            "type": ["object", "null"],
            "properties": {
                "language": {
                    "type": ["string", "null"],
                    "pattern": f"^{protocol.LANGUAGE_PATTERN}$",
                    "description": "The language spoken, such as `en`. Null detects it.",
                }
            },
        },
        "turn_detection": {
            "oneOf": [ref("TurnDetectionSettings"), {"type": "null"}],
            "description": "Null turns it off: you then end each turn with "
            "`input_audio_buffer.commit`.",
        },
        "tools": {
            "type": "array",
            "maxItems": protocol.MAX_TOOLS,
            "items": ref("ToolSettings"),
        },
        "tool_choice": ref("ToolChoice"),
        "temperature": _range("number", protocol.TEMPERATURE_RANGE, "Higher is more varied."),
        "speed": _range("number", protocol.SPEED_RANGE, "Speaking speed; 1 is normal."),
        "max_response_output_tokens": tokens,
        "max_output_tokens": {
            **tokens,
            "description": "Another name for `max_response_output_tokens`, which wins if both are set.",
        },
    }
    return obj(
        properties,
        optional=properties,
        description="Every field is optional and keeps its current value when left out. Fields not "
        "listed here are ignored, including `model`: the runner serves one model.",
    )


def _session_schemas(voices: Sequence[str] | None) -> dict[str, Schema]:
    tool = {
        "type": {"const": "function"},
        "name": {"type": "string", "pattern": f"^{protocol.TOOL_NAME_PATTERN}$"},
        "description": STRING,
        "parameters": {"type": "object", "description": "JSON Schema of the arguments."},
    }
    detection = {
        "type": {"const": "server_vad"},
        "threshold": _range("number", protocol.VAD_THRESHOLD_RANGE, "Higher needs louder speech."),
        "prefix_padding_ms": _range(
            "integer", protocol.VAD_PREFIX_PADDING_MS_RANGE, "Audio kept from before speech began."
        ),
        "silence_duration_ms": _range(
            "integer", protocol.VAD_SILENCE_DURATION_MS_RANGE, "Silence that ends a turn."
        ),
        "create_response": {"type": "boolean", "description": "Reply when a turn ends."},
        "interrupt_response": {
            "type": "boolean",
            "description": "Stop a reply when the caller starts speaking.",
        },
    }
    session = {
        "id": {"type": "string", "description": "The Livepeer session ID."},
        "object": {"const": "realtime.session"},
        "model": STRING,
        "modalities": {"type": "array", "items": {"enum": list(protocol.MODALITIES)}},
        "instructions": STRING,
        "voice": STRING,
        "speed": {"type": "number"},
        "input_audio_format": {"enum": list(protocol.AUDIO_FORMATS)},
        "output_audio_format": {"enum": list(protocol.AUDIO_FORMATS)},
        "input_audio_transcription": obj({"model": STRING, "language": NULLABLE_STRING}),
        "turn_detection": {
            "oneOf": [
                {**ref("TurnDetectionSettings"), "required": list(detection)},
                {"type": "null"},
            ]
        },
        "tools": {"type": "array", "items": ref("ToolSettings")},
        "tool_choice": ref("ToolChoice"),
        "temperature": {"type": "number"},
        "max_response_output_tokens": {"oneOf": [{"type": "integer"}, {"const": "inf"}]},
    }
    client_secret = {
        "value": STRING,
        "expires_at": {"type": "integer", "description": "Unix seconds."},
    }
    ice_server = {
        "urls": {"oneOf": [STRING, {"type": "array", "items": STRING}]},
        "username": STRING,
        "credential": STRING,
    }
    return {
        "SessionSettings": _session_settings(voices),
        "TurnDetectionSettings": obj(detection, optional=detection),
        "ToolSettings": obj(tool, optional=("type", "description", "parameters")),
        "ToolChoice": {
            "oneOf": [
                {"enum": list(protocol.TOOL_CHOICES)},
                obj({"type": {"const": "function"}, "name": STRING}),
            ]
        },
        "Session": obj(session, description="The settings in force."),
        "MintedSession": obj(
            {
                **session,
                "client_secret": obj(client_secret),
                "ice_servers": {
                    "type": "array",
                    "description": "Pass to `RTCPeerConnection`.",
                    "items": obj(ice_server, optional=("username", "credential")),
                },
            }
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
    return {
        "MessageInput": obj(
            {
                "id": item_id,
                "type": {"const": "message"},
                "role": {"enum": list(protocol.MESSAGE_ROLES)},
                "content": {
                    "type": "array",
                    "minItems": 1,
                    "items": obj(
                        {"type": {"enum": list(protocol.CLIENT_TEXT_PARTS)}, "text": STRING}
                    ),
                },
            },
            optional=("id",),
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
        "ContentPart": {
            "oneOf": [
                obj(
                    {"type": {"const": "input_audio"}, "transcript": NULLABLE_STRING},
                    description="What the caller said. Null until it is transcribed.",
                ),
                obj({"type": {"const": "audio"}, "transcript": STRING}),
                obj({"type": {"enum": list(protocol.CLIENT_TEXT_PARTS)}, "text": STRING}),
            ]
        },
        "MessageItem": obj(
            {
                **stored,
                "type": {"const": "message"},
                "role": {"enum": list(protocol.MESSAGE_ROLES)},
                "content": {"type": "array", "items": ref("ContentPart")},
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
                "status": {"enum": ["in_progress", "completed", "cancelled", "failed"]},
                "status_details": {
                    "type": ["object", "null"],
                    "description": "Why a response was cancelled (`reason`) or failed (`error`).",
                },
                "output": {"type": "array", "items": ref("Item")},
                "voice": STRING,
                "modalities": {"type": "array", "items": {"enum": list(protocol.MODALITIES)}},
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
        {"audio": PCM16},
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
        "Add a message, or a tool's result.",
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
        "Ask for a reply. Cancels one in progress.",
        {
            "response": {
                **ref("SessionSettings"),
                "description": "Settings for this reply only.",
            }
        },
        ("response",),
    ),
    "response.cancel": ("Stop the reply in progress.", {}, ()),
}

SERVER_EVENTS: Events = {
    "session.created": ("The call is ready.", {"session": ref("Session")}, ()),
    "session.updated": ("The settings changed.", {"session": ref("Session")}, ()),
    "input_audio_buffer.speech_started": (
        "The caller started speaking. Interrupts a reply unless `interrupt_response` is off.",
        {"audio_start_ms": MILLISECONDS, "item_id": {"type": "null"}},
        (),
    ),
    "input_audio_buffer.speech_stopped": (
        "The caller stopped speaking.",
        {"audio_end_ms": MILLISECONDS, "item_id": {"type": "null"}},
        (),
    ),
    "input_audio_buffer.committed": (
        "The caller's turn became a conversation item.",
        {"previous_item_id": NULLABLE_STRING, "item_id": STRING},
        (),
    ),
    "input_audio_buffer.cleared": ("The uncommitted audio was dropped.", {}, ()),
    "conversation.item.created": (
        "An item was added.",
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
        {"item_id": STRING, "content_index": INDEX, "transcript": STRING},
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
    "response.audio_transcript.delta": (
        "More text of a spoken reply. Runs ahead of the audio.",
        {**PART_POSITION, "delta": STRING},
        (),
    ),
    "response.audio_transcript.done": (
        "The full text of a spoken reply.",
        {**PART_POSITION, "transcript": STRING},
        (),
    ),
    "response.audio.delta": (
        "WebSocket only. Speech to play, sent as fast as it is made.",
        {**PART_POSITION, "delta": PCM16},
        (),
    ),
    "response.audio.done": ("All speech of the message was made.", PART_POSITION, ()),
    "response.text.delta": ("More text of a text reply.", {**PART_POSITION, "delta": STRING}, ()),
    "response.text.done": ("The full text reply.", {**PART_POSITION, "text": STRING}, ()),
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
    return {
        "/session": {
            "post": {
                "operationId": "create_session",
                "summary": "Set up a call and get its client secret",
                "description": "Asking again for the same reservation voids the earlier secret. "
                "`GET /session` does the same with query parameters, which can only hold text "
                "settings such as `voice` and `instructions`.",
                "requestBody": {"required": False, "content": json_content(ref("SessionSettings"))},
                "responses": {
                    "200": json_response("The call's settings and secret", ref("MintedSession")),
                    **_errors(
                        {
                            400: "A setting is invalid; `param` names it",
                            409: "This reservation already has a call",
                            503: "The runner is full. Release the reservation and try later",
                        }
                    ),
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
                        "description": "The `id` from `POST /session`.",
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
                "description": "The `client_secret.value` from `POST /session`.",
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
