"""Draft a pipeline manifest from a ComfyUI workflow.

    python -m comfystream.pipelines.init workflow.json --api workflow-api.json \\
        --id family.name --out pipelines/family/name [--registry]

Reads the UI-format workflow (what ComfyUI saves) and writes into ``--out``:

* ``workflow-api.json``  a copy of the API-format export the runner executes
* ``snapshot.yaml``      ComfyUI-Manager snapshot built from each node's
                         ``properties`` (``aux_id`` + ``ver`` commit -> git node;
                         ``cnr_id`` + registry version -> cnr node; ``cnr_id`` +
                         commit -> git node when ``--registry`` resolves its repo)
* ``pipeline.yaml``      manifest draft: models from ``properties.models`` (url +
                         directory), every other model-looking widget value
                         listed as a TODO, and a realtime block guessing the
                         prompt node

Anything the workflow does not say (hashes, HF revisions, engine recipes,
requirements) is written as a TODO, and the manifest loader rejects TODOs. A
draft therefore has to be completed before it can be provisioned.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

SHA1 = re.compile(r"^[0-9a-f]{40}$")
CORE = "comfy-core"
MODEL_SUFFIXES = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".engine", ".gguf")
TODO = "TODO"


def _registry_repo(cnr_id: str) -> str:
    """GitHub repository for a Comfy registry id ("" when unknown)."""
    try:
        with urllib.request.urlopen(f"https://api.comfy.org/nodes/{cnr_id}", timeout=15) as r:
            return str(json.load(r).get("repository") or "")
    except Exception:
        return ""


def node_packs(
    ui: dict[str, Any], resolve: Callable[[str], str] | None = None
) -> tuple[dict[str, dict], dict[str, str], list[str]]:
    """(git_custom_nodes, cnr_custom_nodes, unresolved notes) from UI node properties."""
    git: dict[str, dict] = {}
    cnr: dict[str, str] = {}
    notes: list[str] = []
    for node in ui.get("nodes", []):
        props = node.get("properties") or {}
        cnr_id, aux_id, ver = props.get("cnr_id"), props.get("aux_id"), str(props.get("ver", ""))
        if cnr_id == CORE:
            continue
        if aux_id and SHA1.match(ver):
            git.setdefault(f"https://github.com/{aux_id}", {"hash": ver, "disabled": False})
        elif cnr_id and SHA1.match(ver):
            repo = resolve(cnr_id) if resolve else ""
            if repo:
                git.setdefault(repo.rstrip("/"), {"hash": ver, "disabled": False})
            else:
                key = f"{cnr_id}@{ver[:7]}"
                if key not in notes:
                    notes.append(key)
        elif cnr_id and ver:
            cnr.setdefault(str(cnr_id), ver)
        elif not cnr_id and not aux_id and node.get("type") not in ("Note", "Reroute"):
            note = f"{node.get('type')} (no pack metadata; installed by hand?)"
            if note not in notes:
                notes.append(note)
    return git, cnr, notes


def model_refs(ui: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """(declared models from properties.models, other model-like widget values)."""
    declared: dict[str, dict] = {}
    loose: list[str] = []
    for node in ui.get("nodes", []):
        for model in (node.get("properties") or {}).get("models") or []:
            name = str(model.get("name", ""))
            if name and model.get("url"):
                declared.setdefault(name, model)
        for value in node.get("widgets_values") or []:
            if isinstance(value, str) and value.lower().endswith(MODEL_SUFFIXES):
                if value not in declared and value not in loose:
                    loose.append(value)
    return list(declared.values()), loose


def prompt_nodes(api: dict[str, Any]) -> list[str]:
    return [
        node_id
        for node_id, node in api.items()
        if isinstance(node, dict) and isinstance(node.get("inputs", {}).get("prompt"), str)
    ]


def draft(
    ui: dict[str, Any],
    api: dict[str, Any],
    pipeline_id: str,
    resolve: Callable[[str], str] | None = None,
) -> tuple[dict, dict, list[str]]:
    """(manifest, snapshot, notes) for the given workflow pair."""
    git, cnr, notes = node_packs(ui, resolve)
    declared, loose = model_refs(ui)
    models = []
    for model in declared:
        directory = str(model.get("directory", "")).strip("/") or TODO
        models.append(
            {
                "model": Path(model["name"]).stem.lower().replace("_", "-"),
                "url": model["url"],
                "paths": [{"path": f"models/{directory}/{model['name']}"}],
                "hashes": [
                    {
                        "hash": str(model.get("hash", TODO)),
                        "type": str(model.get("hash_type", "SHA256")).upper(),
                    }
                ],
            }
        )
    notes += [f"model {value}: add a url or hf entry (from widget values)" for value in loose]
    if not models:
        notes.append("no properties.models in the workflow; models list is empty")
    snapshot = {
        "comfyui": TODO,
        "git_custom_nodes": git,
        "cnr_custom_nodes": cnr,
        "file_custom_nodes": [],
        "pips": {},
    }
    manifest = {
        "id": pipeline_id,
        "version": 1,
        "kind": "realtime",
        "description": TODO,
        "workflow": "workflow-api.json",
        "snapshot": "snapshot.yaml",
        "models": models,
        "x-comfystream": {
            "env_group": TODO,
            "requirements": {"min_vram_mb": 0, "min_compute_capability": "8.6"},
            "engines": [],
            "realtime": {
                "backend": "comfy_workflow",
                "model": TODO,
                "cold_start_s": 30,
                "options": {"prompt_nodes": prompt_nodes(api), "width": 512, "height": 512},
                "presets": {},
            },
        },
    }
    return manifest, snapshot, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("workflow", help="UI-format workflow JSON (as saved by ComfyUI)")
    parser.add_argument("--api", required=True, help="API-format export of the same workflow")
    parser.add_argument("--id", required=True, help="manifest id, e.g. streamdiffusion.sdxl-turbo")
    parser.add_argument("--out", required=True, help="directory to write the draft into")
    parser.add_argument(
        "--registry",
        action="store_true",
        help="resolve registry ids pinned to commits via api.comfy.org (network)",
    )
    parser.add_argument("--force", action="store_true", help="overwrite an existing draft")
    args = parser.parse_args(argv)
    ui = json.loads(Path(args.workflow).read_text(encoding="utf-8"))
    api = json.loads(Path(args.api).read_text(encoding="utf-8"))
    if "nodes" not in ui:
        parser.error(f"{args.workflow} is not a UI-format workflow (no 'nodes')")
    if "nodes" in api or not all(isinstance(v, dict) and "class_type" in v for v in api.values()):
        parser.error(f"{args.api} is not an API-format workflow")
    out = Path(args.out)
    if (out / "pipeline.yaml").exists() and not args.force:
        parser.error(f"{out}/pipeline.yaml exists (use --force)")
    out.mkdir(parents=True, exist_ok=True)
    manifest, snapshot, notes = draft(ui, api, args.id, _registry_repo if args.registry else None)
    shutil.copyfile(args.api, out / "workflow-api.json")
    (out / "snapshot.yaml").write_text(yaml.safe_dump(snapshot, sort_keys=False))
    header = "# Draft from comfystream.pipelines.init: replace every TODO before provisioning.\n"
    if notes:
        header += "".join(f"# TODO: {note}\n" for note in notes)
    (out / "pipeline.yaml").write_text(header + yaml.safe_dump(manifest, sort_keys=False))
    print(f"wrote {out}/pipeline.yaml, snapshot.yaml, workflow-api.json")
    for note in notes:
        print(f"  TODO {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
