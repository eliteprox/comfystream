"""The OpenAPI document of one catalog app: one model, one operation.

The catalog runner serves several models, and each is an app of its own on the
network. A caller reaches one app and calls its path there, so each app has its
own document with paths relative to the app.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from comfystream.openapi.common import Schema, document, json_content, json_response, obj

VERSION = "2.0.0"

# Catalog operation -> the path an app serves it at.
PATHS = {
    "images_generations": "/v1/images/generations",
    "audio_transcriptions": "/v1/audio/transcriptions",
    "audio_speech": "/v1/audio/speech",
    "image_transformations": "/v1/images/edits",
    "music_generations": "/v1/music/generations",
    "meshes_generations": "/v1/meshes/generations",
}

SERVERS = [
    {
        "url": "{app_url}",
        "variables": {
            "app_url": {
                "default": "https://node.example/apps/runner-id/app",
                "description": "The app's URL from discovery, without a trailing slash.",
            }
        },
    }
]

# The sides `size` is offered in. It lists sizes because a caller pays for a refused request
# too, so it has to learn the model's limits before it sends one.
SIDES = (256, 512, 768, 1024, 1280, 1536)

ERROR = obj({"error": obj({"type": {"type": "string"}, "message": {"type": "string"}})})
ARTIFACTS = obj(
    {
        "created": {"type": "integer"},
        "model": {"type": "string"},
        "data": {
            "type": "array",
            "items": obj(
                {
                    "b64_json": {"type": "string", "contentEncoding": "base64"},
                    "media_type": {"type": "string"},
                },
                optional=("media_type",),
            ),
        },
    },
    optional=("model",),
)

# The audio formats the openai.speech.v1 profile answers with, and their content types.
SPEECH_FORMATS = {
    "mp3": "audio/mpeg",
    "opus": "audio/opus",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "pcm": "audio/L16;rate=24000",
}


def sizes(properties: Mapping[str, Schema]) -> list[str]:
    """Every WIDTHxHEIGHT of the usual sides that the model's own limits allow."""

    def allowed(side: str) -> list[int]:
        limits = properties[side]
        return [n for n in SIDES if limits["minimum"] <= n <= limits["maximum"]]

    return [f"{width}x{height}" for width in allowed("width") for height in allowed("height")]


def _transcription(schema: Schema) -> dict[str, Any]:
    del schema["properties"]["audio"]
    schema["required"].remove("audio")
    schema["required"].append("file")
    schema["properties"]["response_format"] = {"type": "string", "const": "json"}
    inline = copy.deepcopy(schema)
    schema["properties"]["file"] = {"type": "string", "format": "binary"}
    inline["properties"]["file"] = {
        "type": "string",
        "pattern": r"^data:[^,]+;base64,",
        "description": "Inline base64 audio data URL. Remote URLs and filesystem paths are "
        "rejected.",
    }
    return {"multipart/form-data": {"schema": schema}, **json_content(inline)}


def _json_request(operation: str, schema: Schema) -> dict[str, Any]:
    properties = schema["properties"]
    if operation == "images_generations":
        properties["size"] = {
            "type": "string",
            "enum": sizes(properties),
            "description": "Instead of `width` and `height`, which take any size in their limits.",
        }
        properties["n"] = {"type": "integer", "const": 1}
        properties["response_format"] = {"type": "string", "const": "b64_json"}
    if "image" in properties:
        properties["image"]["description"] = (
            "Inline data URL with base64 encoded image; paths and remote URLs are rejected."
        )
    if operation == "image_transformations":
        properties["response_format"] = {"type": "string", "const": "b64_json"}
        properties["n"] = {"type": "integer", "const": 1}
        binary = copy.deepcopy(schema)
        binary["properties"]["image"] = {"type": "string", "format": "binary"}
        return {"multipart/form-data": {"schema": binary}, **json_content(schema)}
    return json_content(schema)


def catalog_document(name: str, capability: Mapping[str, Any]) -> dict[str, Any]:
    """The document of the app that serves catalog entry ``name``."""
    operation, model = capability["operation"], capability["model"]["source"]
    schema = copy.deepcopy(capability["input_schema"])
    schema["properties"]["model"] = {"type": "string", "const": model}
    schema["required"].append("model")
    if operation == "audio_transcriptions":
        content = _transcription(schema)
        success = json_response("Completed model response", obj({"text": {"type": "string"}}))
    elif operation == "audio_speech":
        properties = schema["properties"]
        properties["response_format"] = {
            "type": "string",
            "enum": list(SPEECH_FORMATS),
            "description": "The audio format the answer is encoded in. Defaults to mp3.",
        }
        content = _json_request(operation, schema)
        success = {
            "description": "The synthesized speech, encoded in response_format.",
            "content": {
                ctype: {"schema": {"type": "string", "format": "binary"}}
                for ctype in SPEECH_FORMATS.values()
            },
        }
    else:
        content = _json_request(operation, schema)
        success = json_response("Completed model response", ARTIFACTS)
    error = json_response("Request, capacity or execution failure", ERROR)
    return document(
        title=f"ComfyStream {name}",
        version=VERSION,
        description=capability["description"],
        servers=SERVERS,
        schemas={},
        paths={
            PATHS[operation]: {
                "post": {
                    "operationId": name,
                    "description": capability["description"],
                    "requestBody": {"required": True, "content": content},
                    "responses": {
                        "200": success,
                        **{str(status): error for status in (400, 413, 415, 502, 503, 504)},
                    },
                }
            }
        },
    )
