"""Engine builders that manifests call from ``x-comfystream.engines``.

    python -m comfystream.pipelines.engines streamdiffusion \\
        --workflow <workflow-api.json> --node 52 \\
        --engine-root /workspace/ComfyUI/models/ComfyStream--engines --output <marker>

``streamdiffusion`` pre-builds the dynamic-shape TensorRT engines (UNet with
its ControlNets, VAE encoder and decoder; 384-1024 px, batch 1-4) that
StreamDiffusion would otherwise compile inside the first stream on a new GPU
arch. It reads the workflow's ControlNetTRTConfig node, points ``engine_dir``
at ``<engine-root>/sm<cc>``, which is the directory the runtime uses
(comfy_backend.engine_dir_for_device), and calls StreamDiffusion with
``compile_engines_only=True``. After a successful build it writes ``--output``
as a marker, so provisioning can tell the engines exist for this workflow on
this arch.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

CONFIG_CLASS = "ControlNetTRTConfig"
NODE_PACK = "ComfyUI-StreamDiffusion"
CONTROLNET_ENGINE = "cnet.engine"


def config_inputs(workflow: dict[str, Any], node_id: str) -> dict[str, Any]:
    """Literal inputs of the config node; linked inputs ([node, slot]) become None."""
    node = workflow.get(node_id)
    if not isinstance(node, dict) or node.get("class_type") != CONFIG_CLASS:
        raise ValueError(f"node {node_id} is not a {CONFIG_CLASS}")
    return {
        key: (
            None
            if isinstance(value, list) and len(value) == 2 and isinstance(value[1], int)
            else value
        )
        for key, value in node["inputs"].items()
    }


def engine_dir(engine_root: str | Path, compute_capability: tuple[int, int]) -> str:
    major, minor = compute_capability
    return str(Path(engine_root) / f"sm{major}{minor}")


def missing_controlnet_engines(engine_dir_path: str | Path, model_ids: list[str]) -> list[str]:
    """ControlNets with no compiled engine under StreamDiffusion's naming in engine_dir."""
    root = Path(engine_dir_path)
    return [
        model_id
        for model_id in model_ids
        if not any(root.glob(f"controlnet_{model_id.replace('/', '_')}--*/{CONTROLNET_ENGINE}"))
    ]


def _load_pack(workspace: Path):
    for path in (str(workspace), str(workspace / "custom_nodes")):
        if path not in sys.path:
            sys.path.insert(0, path)
    return importlib.import_module(NODE_PACK)


def build_streamdiffusion(
    workflow_path: Path,
    node_id: str,
    engine_root: str,
    output: Path,
    *,
    workspace: Path = Path("/workspace/ComfyUI"),
    compute_capability: tuple[int, int] | None = None,
    load_pack: Callable[[Path], Any] = _load_pack,
    create_wrapper: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    workflow = json.loads(workflow_path.read_text(encoding="utf-8"))
    inputs = config_inputs(workflow, node_id)
    if compute_capability is None:
        import torch

        compute_capability = torch.cuda.get_device_capability(0)
    inputs["engine_dir"] = engine_dir(engine_root, compute_capability)
    inputs["compile_engines_only"] = True
    pack = load_pack(workspace)
    (config,) = pack.NODE_CLASS_MAPPINGS[CONFIG_CLASS]().build_config(**inputs)
    if create_wrapper is None:
        from streamdiffusion import create_wrapper_from_config as create_wrapper
    started = time.monotonic()
    create_wrapper(config, compile_engines_only=True)
    controlnet_ids = [cn.get("model_id") for cn in config.get("controlnets") or []]
    missing = missing_controlnet_engines(inputs["engine_dir"], controlnet_ids)
    if missing:
        # StreamDiffusion logs a failed ControlNet compile as a warning and goes
        # on with the PyTorch ControlNet, which streams at a few seconds a frame.
        raise RuntimeError(f"ControlNet engines were not built: {', '.join(missing)}")
    record = {
        "workflow": str(workflow_path),
        "node": node_id,
        "engine_dir": inputs["engine_dir"],
        "model_id": config.get("model_id"),
        "controlnets": controlnet_ids,
        "build_s": round(time.monotonic() - started, 1),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="builder", required=True)
    sd = sub.add_parser("streamdiffusion", help="pre-build StreamDiffusion TensorRT engines")
    sd.add_argument("--workflow", required=True, type=Path)
    sd.add_argument("--node", required=True, help=f"id of the {CONFIG_CLASS} node")
    sd.add_argument("--engine-root", required=True)
    sd.add_argument("--output", required=True, type=Path, help="marker written on success")
    sd.add_argument("--workspace", default="/workspace/ComfyUI", type=Path)
    args = parser.parse_args(argv)
    record = build_streamdiffusion(
        args.workflow, args.node, args.engine_root, args.output, workspace=args.workspace
    )
    print(json.dumps(record))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
