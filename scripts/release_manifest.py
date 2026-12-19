"""Generate the model-to-document index from the exact release bytes."""
import hashlib
import json
import re
import sys
from pathlib import Path


def manifest(folder: Path, sha: str) -> dict:
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Expected full release commit")
    models = {}
    for path in sorted(folder.glob("*.openapi.json")):
        data = path.read_bytes()
        if len(data) > 1024 * 1024:
            raise ValueError(path)
        ids = {
            media["schema"]["properties"]["model"]["const"]
            for operation in json.loads(data)["paths"].values()
            for media in operation.get("post", {}).get("requestBody", {}).get("content", {}).values()
            if "const" in media["schema"].get("properties", {}).get("model", {})
        }
        if path.name == "voice-agent.openapi.json":
            ids = {"voice-agent"}
        if len(ids) != 1 or ids & models.keys():
            raise ValueError(f"Missing or ambiguous model for {path}")
        models[ids.pop()] = {
            "openapi_url": f"https://github.com/eliteprox/comfystream/releases/download/openapi-{sha}/{path.name}",
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    if not models:
        raise ValueError("Empty release")
    return {"revision": sha, "models": models}


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    (folder / "manifest.json").write_text(
        json.dumps(manifest(folder, sys.argv[2]), indent=2, sort_keys=True) + "\n", encoding="utf8"
    )
