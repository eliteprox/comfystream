"""Catalogue of pipeline manifests, for publishing (e.g. in ComfyUI-Stream-Pack).

    python -m comfystream.pipelines.index pipelines/ --source eliteprox/comfystream@<ref> \\
        > pipelines/index.yaml

Walks every pipeline.yaml under the given roots (skipping drafts/) and prints one
entry per manifest: id, kind, path, revision, backend, model, node packs, model
sources and hardware requirements. The revision lets a runner or a fleet tool
tell whether what it runs matches the catalogue.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import yaml

from comfystream.pipelines.manifest import ManifestError, load_manifest


def entries(roots: list[Path], relative_to: Path) -> list[dict[str, Any]]:
    out = []
    for root in roots:
        for path in sorted(root.rglob("pipeline.yaml")):
            if "drafts" in path.relative_to(root).parts:
                continue
            manifest = load_manifest(path)
            req = manifest.requirements
            realtime = manifest.realtime or {}
            out.append(
                {
                    "id": manifest.id,
                    "kind": manifest.kind,
                    "description": manifest.description,
                    "path": path.parent.resolve().relative_to(relative_to.resolve()).as_posix(),
                    "revision": manifest.revision(),
                    "backend": realtime.get("backend", ""),
                    "model": realtime.get("model", ""),
                    "env_group": manifest.env_group,
                    "node_packs": manifest.custom_nodes(),
                    "models": [
                        model.hf_repo if model.is_hf else model.url for model in manifest.models
                    ],
                    "engines": [engine.name for engine in manifest.engines],
                    "requirements": {
                        "min_vram_mb": req.min_vram_mb,
                        "min_compute_capability": ".".join(map(str, req.min_compute_capability)),
                    },
                    "params": list((realtime.get("options") or {}).get("params") or []),
                    "presets": sorted(realtime.get("presets") or {}),
                }
            )
    ids = [entry["id"] for entry in out]
    duplicates = sorted({item for item in ids if ids.count(item) > 1})
    if duplicates:
        raise ManifestError(f"duplicate manifest ids {duplicates}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("roots", nargs="+", type=Path, help="directories holding manifests")
    parser.add_argument("--source", default="", help="where the paths live, e.g. org/repo@ref")
    parser.add_argument("--relative-to", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        catalogue = entries(args.roots, args.relative_to)
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    document = {"version": 1, "source": args.source, "pipelines": catalogue}
    sys.stdout.write(yaml.safe_dump(document, sort_keys=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
