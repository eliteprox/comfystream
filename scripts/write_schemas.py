"""Write the canonical OpenAPI files the runners serve and the site ships.

The files under ``website/schemas/`` are the exact bytes each runner's
control-plane route answers with, so the site, the runners and the digest
manifest cannot drift apart. Run from the repository root:

    python scripts/write_schemas.py

The runners serve the same documents from code
(``python -m comfystream.openapi``); this script fixes the file names, the
byte layout and the digest manifest. The manifest maps each model to the
control-plane path its runner serves its document at, on the runner's own
domain, and the sha256 of the exact bytes.
"""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from comfystream.openapi.__main__ import documents  # noqa: E402
from comfystream.openapi.canonical import document_bytes  # noqa: E402
from comfystream.openapi.voice import voice_document  # noqa: E402

SITE = ROOT / "website" / "schemas"

# Each document's control-plane route on its runner, the registered app it
# belongs to, and the model it describes. The voice agent serves its document
# at the process root; catalog apps at their own control path. The voice file is
# the generic document (no voices: they depend on the deployment, and GET
# /status lists them), the bytes a runner answers with before its engines are
# loaded; a loaded runner's /openapi.json lists its own voices in the same shape.
DOCS = {
    "ace-music": ("/catalog/ace-music/openapi.json", "music", "ACE-Step/Ace-Step1.5"),
    "birefnet": ("/catalog/birefnet/openapi.json", "image-edit", "ZhengPeng7/BiRefNet"),
    "flux-image": (
        "/catalog/flux-image/openapi.json",
        "text-to-image",
        "black-forest-labs/FLUX.2-klein-4B",
    ),
    "triposr": ("/catalog/triposr/openapi.json", "image-to-3d", "stabilityai/TripoSR"),
    "voice-agent": ("/openapi.json", "live/voice-agent", "voice-agent"),
    "whisper": ("/catalog/whisper/openapi.json", "transcription", "openai/whisper-large-v3-turbo"),
}

LIMIT_BYTES = 1024 * 1024

# In-band signal of the manifest's shape, so a client can tell it apart
# without guessing: 1 was the retired release-download shape (revision +
# per-model openapi_url); 2 is app + openapi_path + sha256. See the migration
# note in docs/handoffs/same-domain-schemas.md.
MANIFEST_VERSION = 2

SERVING = (
    "Each document is served by its own runner, on the runner's own domain, at "
    "openapi_path: a free control-plane GET, never a metered inference call. "
    "Resolve openapi_path against the app's control URL, which discovery "
    "reports as the app's url; it is the same domain as the capability. The "
    "bytes at each path are exactly the sha256 listed here and the bytes of "
    "the matching file in this folder."
)


def write(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    available = documents()
    for name in sorted(DOCS):
        document = voice_document() if name == "voice-agent" else available[name]
        (folder / f"{name}.openapi.json").write_bytes(document_bytes(document))


def manifest(folder: Path) -> dict:
    models = {}
    for name, (path, app, model) in sorted(DOCS.items()):
        data = (folder / f"{name}.openapi.json").read_bytes()
        if len(data) > LIMIT_BYTES:
            raise ValueError(f"{name}.openapi.json exceeds {LIMIT_BYTES} bytes")
        document = json.loads(data)
        ids = {
            media["schema"]["properties"]["model"]["const"]
            for operation in document["paths"].values()
            for media in operation.get("post", {})
            .get("requestBody", {})
            .get("content", {})
            .values()
            if "const" in media["schema"].get("properties", {}).get("model", {})
        }
        if name == "voice-agent":
            ids = {"voice-agent"}
        if ids != {model}:
            raise ValueError(f"{name}.openapi.json: expected model {model}, found {sorted(ids)}")
        models[model] = {
            "app": app,
            "openapi_path": path,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return {"manifest_version": MANIFEST_VERSION, "models": models, "serving": SERVING}


def main() -> None:
    write(SITE)
    (SITE / "manifest.json").write_text(
        json.dumps(manifest(SITE), indent=2, sort_keys=True) + "\n", encoding="utf8"
    )


if __name__ == "__main__":
    main()
