"""Parts every comfystream OpenAPI document shares. Plain dicts in and out."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

Schema = dict[str, Any]

# Paths are relative to the app the caller reached through the network, never to
# the address the document was downloaded from.
SERVERS = [
    {
        "url": "{app_url}",
        "variables": {
            "app_url": {
                "default": "https://node.example/apps/runner-id/session/session-id/app",
                "description": "The app_url from the reservation response, without a trailing slash.",
            }
        },
    }
]


def document(
    *,
    title: str,
    version: str,
    description: str,
    paths: Mapping[str, Any],
    schemas: Mapping[str, Schema],
    security_schemes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    components: dict[str, Any] = {"schemas": dict(schemas)}
    if security_schemes:
        components["securitySchemes"] = dict(security_schemes)
    return {
        "openapi": "3.1.0",
        "info": {"title": title, "version": version, "description": description},
        "servers": SERVERS,
        "paths": dict(paths),
        "components": components,
    }


def ref(name: str) -> Schema:
    return {"$ref": f"#/components/schemas/{name}"}


def obj(properties: Mapping[str, Any], *, optional: Iterable[str] = (), **extra: Any) -> Schema:
    """An object schema whose properties are required unless named in ``optional``."""
    skip = set(optional)
    return {
        "type": "object",
        "properties": dict(properties),
        "required": [name for name in properties if name not in skip],
        **extra,
    }


def tagged_union(variants: Mapping[str, str], **extra: Any) -> Schema:
    """``oneOf`` over named schemas, told apart by ``type``. Maps type -> schema name."""
    return {
        "oneOf": [ref(name) for name in variants.values()],
        "discriminator": {
            "propertyName": "type",
            "mapping": {kind: ref(name)["$ref"] for kind, name in variants.items()},
        },
        **extra,
    }


def json_content(schema: Schema) -> dict[str, Any]:
    return {"application/json": {"schema": schema}}


def json_response(description: str, schema: Schema) -> dict[str, Any]:
    return {"description": description, "content": json_content(schema)}
