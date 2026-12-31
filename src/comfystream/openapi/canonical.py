"""The exact bytes of every OpenAPI document the runners serve.

One layout for the generated document, so the runner's control-plane route,
the site's copy under ``website/schemas/`` and the digest manifest can never
drift apart.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def document_bytes(document: dict[str, Any]) -> bytes:
    """The document serialized the way the runners serve and the site ships it."""
    return (json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def document_digest(document: dict[str, Any]) -> str:
    return hashlib.sha256(document_bytes(document)).hexdigest()
