"""Write the documents that runners advertise: ``python -m comfystream.openapi OUT``.

The runners listen on loopback, so a caller on the network can't read their own
``/openapi.json``. These files are published instead, and each runner is given
the address of its own (``--openapi-url``, or ``openapi_url`` in a catalog
deployment).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from stream_pack.catalog import load_catalog

from comfystream.openapi.catalog import PATHS, catalog_document
from comfystream.openapi.voice import voice_document


def documents() -> dict[str, dict]:
    """File name -> document, for the voice agent and every model the catalog runner can serve."""
    catalog = {
        name: catalog_document(name, entry.document)
        for name, entry in load_catalog().items()
        if entry.document["operation"] in PATHS
    }
    # Without voices: they differ between deployments, and `GET /status` lists them.
    return {"voice-agent": voice_document(), **catalog}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path)
    out = parser.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    for name, value in documents().items():
        text = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        (out / f"{name}.openapi.json").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
