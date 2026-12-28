"""ComfyStream workflow realtime backend (e.g. StreamDiffusion TensorRT sd-turbo)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from fractions import Fraction
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, cast

import av
import numpy as np
import torch

from comfystream.realtime.params import ParamError, schema_for, spec_params
from comfystream.realtime.spec import RealtimePipelineSpec

if TYPE_CHECKING:
    from comfystream.pipeline import Pipeline

_REPO_ROOT = Path(__file__).resolve().parents[3]
PROMPT_PARAMS = ("prompt", "negative_prompt")
TEXT_PARAMS = {"prompt", "negative_prompt"}
# Sampler input carrying every ControlNet strength as JSON {"<index>": scale}.
SCALES_INPUT = "conditioning_scales"
IO_CONVERSIONS = {
    "LoadImage": "LoadTensor",
    "PrimaryInputLoadImage": "LoadTensor",
    "PreviewImage": "SaveTensor",
    "SaveImage": "SaveTensor",
}
# The first frame loads models and may build TensorRT engines for a new GPU arch.
FIRST_FRAME_TIMEOUT_S = 1800.0
# Custom node folders an embedded worker never loads. ComfyStreamNodes is this
# checkout: ComfyStream orchestrates ComfyUI from outside, and the media I/O nodes
# come from Stream Pack's own node pack.
EXCLUDED_CUSTOM_NODES = ("ComfyUI-Manager", "ComfyStreamNodes")


def excluded_custom_nodes(extra: list[str] | None = None) -> list[str]:
    return list(dict.fromkeys([*EXCLUDED_CUSTOM_NODES, *(extra or [])]))


def _resolve(path: str) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    checkout = _REPO_ROOT / candidate
    return checkout if checkout.exists() else Path(str(files("comfystream.assets").joinpath(path)))


def engine_dir_for_device(engine_root: str) -> str:
    major, minor = torch.cuda.get_device_capability(0)
    return str(Path(engine_root) / f"sm{major}{minor}")


class ComfyWorkflowBackend:
    def __init__(self, spec: RealtimePipelineSpec):
        options = spec.options
        if "workflow" not in options:
            raise ValueError(f"{spec.name}: comfy_workflow backend requires options.workflow")
        self.workflow_path = _resolve(str(options["workflow"]))
        self.width = int(options.get("width", 512))
        self.height = int(options.get("height", 512))
        self.workspace = str(options.get("workspace", "/workspace/ComfyUI"))
        self.engine_root = str(options.get("engine_root", ""))
        self.prompt_nodes = [str(node) for node in options.get("prompt_nodes", [])]
        declared = options.get("params")
        self.param_names = [str(name) for name in declared] if declared else list(PROMPT_PARAMS)
        # Flat param -> ControlNet index in the workflow's controlnet list.
        self.controlnet_params = {
            str(name): int(index)
            for name, index in (options.get("controlnet_params") or {}).items()
        }
        unknown = sorted(set(self.controlnet_params) - set(self.param_names))
        if unknown:
            raise ValueError(f"{spec.name}: controlnet_params {unknown} are not in options.params")
        self.max_t_index: int | None = None
        self.size_nodes = [str(node) for node in options.get("size_nodes", [])]
        # Nodes told which stream their frames belong to (a "stream_id" input):
        # the session id, so a new session starts on its own prompt and frames.
        self.stream_id_nodes = [str(node) for node in options.get("stream_id_nodes", [])]
        self.stream_id = ""
        # Param -> (node id, input name) for params whose node input is named
        # differently or lives on another node (e.g. prompt -> CLIPTextEncode.text).
        self.param_inputs: dict[str, tuple[str, str]] = {}
        for name, target in (options.get("param_inputs") or {}).items():
            node, _, input_name = str(target).partition(".")
            if not node or not input_name:
                raise ValueError(f"{spec.name}: param_inputs.{name} must be '<node>.<input>'")
            self.param_inputs[str(name)] = (node, input_name)
        unknown = sorted(set(self.param_inputs) - set(self.param_names))
        if unknown:
            raise ValueError(f"{spec.name}: param_inputs {unknown} are not in options.params")
        names, extra = spec_params(options)
        self.list_params = {
            name
            for name, param in schema_for(spec.backend, names or self.param_names, extra).items()
            if param.kind is list
        }
        self.blacklist_custom_nodes = excluded_custom_nodes(
            options.get("blacklist_custom_nodes")
        )
        # Frames pushed through the graph outside any session, at load and after each
        # session. 0 means one frame per denoising step in t_index_list (at least one),
        # which also replaces every frame StreamDiffusion keeps from the last stream.
        self.warmup_frames = int(options.get("warmup_frames", 0))
        self.batch = 1
        self.workflow: dict[str, Any] = {}
        self.workflow_sha256 = ""
        self._defaults: dict[str, str] = {}
        self.params: dict[str, str] = {}
        self.applied: dict[str, Any] | None = None
        self.pipeline: Pipeline | None = None
        self._frame_lock = asyncio.Lock()

    def _prompt_targets(self) -> list[str]:
        if self.prompt_nodes:
            return self.prompt_nodes
        return [
            node_id
            for node_id, node in self.workflow.items()
            if isinstance(node.get("inputs", {}).get("prompt"), str)
        ]

    def _base_scales(self, inputs: Mapping[str, Any]) -> dict[str, float]:
        raw = inputs.get(SCALES_INPUT)
        if not raw:
            return {}
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        return {str(key): float(value) for key, value in dict(parsed).items()}

    def _node_inputs(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """Translate flat session params into the target node's input values."""
        out: dict[str, Any] = {}
        scales = self._base_scales(inputs)
        for key, value in self.params.items():
            if key in self.param_inputs:
                continue
            if key in self.controlnet_params:
                scales[str(self.controlnet_params[key])] = float(value)
            elif isinstance(value, list):
                # List params (t_index_list, pipeline-defined lists) reach the
                # node as the comma-separated STRING input it parses.
                out[key] = ",".join(str(int(item)) for item in value)
            else:
                out[key] = value
        if self.controlnet_params:
            out[SCALES_INPUT] = json.dumps(scales, sort_keys=True)
        return out

    def _render_workflow(self) -> dict[str, Any]:
        workflow = copy.deepcopy(self.workflow)
        for node_id in self._prompt_targets():
            inputs = workflow[node_id]["inputs"]
            inputs.update(self._node_inputs(inputs))
        for node_id in self.stream_id_nodes:
            workflow[node_id]["inputs"]["stream_id"] = self.stream_id
        for key, (node_id, input_name) in self.param_inputs.items():
            if key in self.params:
                value = self.params[key]
                if isinstance(value, list):
                    value = ",".join(str(int(item)) for item in value)
                workflow[node_id]["inputs"][input_name] = value
        return workflow

    def _read_defaults(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        defaults: dict[str, Any] = {}
        scales = self._base_scales(inputs)
        for key in self.param_names:
            if key in self.controlnet_params:
                index = str(self.controlnet_params[key])
                if index not in scales:
                    raise ValueError(
                        f"{self.workflow_path.name}: {SCALES_INPUT} has no entry {index} for {key}"
                    )
                defaults[key] = scales[index]
            elif key not in inputs:
                continue
            elif key in TEXT_PARAMS:
                defaults[key] = str(inputs[key])
            elif key in self.list_params:
                defaults[key] = [int(item) for item in str(inputs[key]).split(",") if item.strip()]
            else:
                defaults[key] = inputs[key]
        return defaults

    def _check(self, params: Mapping[str, Any]) -> None:
        indexes = params.get("t_index_list")
        if indexes and self.max_t_index is not None and max(indexes) > self.max_t_index:
            raise ParamError(
                "invalid_param",
                "t_index_list",
                f"t_index_list items must be <= {self.max_t_index} (num_inference_steps - 1)",
            )

    def _load_workflow(self) -> None:
        """Read the workflow and derive param defaults; no GPU work."""
        raw = self.workflow_path.read_bytes()
        self.workflow_sha256 = hashlib.sha256(raw).hexdigest()
        workflow = json.loads(raw)
        if self.engine_root:
            engine_dir = engine_dir_for_device(self.engine_root)
            for node in workflow.values():
                if "engine_dir" in node.get("inputs", {}):
                    node["inputs"]["engine_dir"] = engine_dir
        for node_id in self.stream_id_nodes:
            if node_id not in workflow:
                raise ValueError(f"{self.workflow_path.name}: stream_id node {node_id} not found")
        # Nodes that own the generation size (e.g. StreamDiffusion's config node)
        # follow the pipeline's width/height, so one workflow serves several
        # resolutions; StreamDiffusion's dynamic engines cover 384-1024 px.
        for node_id in self.size_nodes:
            if node_id not in workflow:
                raise ValueError(f"{self.workflow_path.name}: size node {node_id} not found")
            workflow[node_id]["inputs"]["width"] = self.width
            workflow[node_id]["inputs"]["height"] = self.height
        self.workflow = workflow
        steps = [
            int(node["inputs"]["num_inference_steps"])
            for node in workflow.values()
            if isinstance(node.get("inputs", {}).get("num_inference_steps"), int)
        ]
        self.max_t_index = min(steps) - 1 if steps else None
        targets = self._prompt_targets()
        self._defaults = self._read_defaults(workflow[targets[0]]["inputs"]) if targets else {}
        for key, (node_id, input_name) in self.param_inputs.items():
            inputs = workflow.get(node_id, {}).get("inputs", {})
            if input_name not in inputs:
                raise ValueError(
                    f"{self.workflow_path.name}: param_inputs.{key} -> {node_id}.{input_name} "
                    "is not a node input"
                )
            value = inputs[input_name]
            if key in self.list_params:
                value = [int(item) for item in str(value).split(",") if item.strip()]
            elif key in TEXT_PARAMS:
                value = str(value)
            self._defaults[key] = value
        self._check(self._defaults)
        self.params = dict(self._defaults)

    async def load(self) -> None:
        self._load_workflow()
        from comfystream.pipeline import Pipeline

        self.pipeline = Pipeline(
            width=self.width,
            height=self.height,
            cwd=self.workspace,
            disable_cuda_malloc=True,
            gpu_only=True,
            preview_method="none",
            blacklist_custom_nodes=self.blacklist_custom_nodes,
            bootstrap_default_prompt=False,
            max_workers=1,
        )
        self.applied = self._render_workflow()
        await self.pipeline.apply_prompts([self.applied], skip_warmup=True)
        # The first frame loads the models, builds missing TensorRT engines and runs
        # the sampler's own warmup, so a session never pays for it.
        await asyncio.wait_for(self.warm(), timeout=FIRST_FRAME_TIMEOUT_S)
        self._require_workflow_active()
        # Warmup is done. Stop the runner so it does not sit in LoadTensor between
        # sessions. Weights and engines stay loaded; cold unload is separate.
        await self.idle()

    def _warm_frame_count(self) -> int:
        if self.warmup_frames > 0:
            return self.warmup_frames
        return max(1, len(self.params.get("t_index_list") or []))

    async def warm(self) -> None:
        """Run black frames through the loaded graph, outside any session."""
        black = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        for index in range(self._warm_frame_count()):
            frame = av.VideoFrame.from_ndarray(black, format="rgb24")
            frame.pts = index
            frame.time_base = Fraction(1, 30)
            await self.process([frame])

    def _require_workflow_active(self) -> None:
        """Fail the load when ComfyStream fell back to its passthrough workflow."""
        # ComfyStream swaps image I/O nodes for tensor I/O (utils.convert_prompt).
        expected = {
            IO_CONVERSIONS.get(node["class_type"], node["class_type"])
            for node in self.workflow.values()
        }
        active = self.pipeline.client.current_prompts if self.pipeline else []
        running = {
            node["class_type"]
            for prompt in active
            for node in cast(Mapping[str, Any], prompt).values()
        }
        if not expected <= running:
            raise RuntimeError(
                f"workflow {self.workflow_path.name} did not run "
                f"(missing nodes: {sorted(expected - running)}); see ComfyUI errors above"
            )

    def defaults(self) -> dict[str, Any]:
        return dict(self._defaults)

    def reset(self) -> None:
        self.params = dict(self._defaults)

    async def scrub(self, session_id: str = "") -> None:
        """Put the workflow prompt back to the file default. Models stay loaded.

        Black frames then replace what the node cache and the sampler still hold
        from the customer's stream, and keep the pipeline warm for the next one.
        """
        self.reset()
        await self.apply(self.defaults(), session_id)
        if self.pipeline is not None:
            # Node state (e.g. FluxKleinStream's prompt and feedback) lives in the
            # ComfyUI process, so it is reset there.
            await self.pipeline.client.scrub_worker()
            await self.warm()

    async def close(self) -> None:
        """Join the nested executor before the supervisor reuses this GPU."""
        if self.pipeline is not None:
            await self.pipeline.stop_prompts(cleanup=True)
            self.pipeline = None

    async def idle(self) -> None:
        """Stop prompt execution without unloading the pipeline."""
        if self.pipeline is not None and self.pipeline.are_prompts_running():
            await self.pipeline.stop_streaming()

    async def apply(self, params: dict[str, Any], session_id: str = "") -> None:
        self._check(params)
        self.stream_id = session_id
        for key, value in params.items():
            if key not in self.param_names:
                continue
            self.params[key] = str(value) if key in TEXT_PARAMS else value
        rendered = self._render_workflow()
        if self.pipeline is None or rendered == self.applied:
            return
        # apply_prompts swaps the stored workflow without executing it. update_prompts
        # validates by running the graph, which blocks here waiting for an input frame.
        # The swap waits for the running prompt, so it must land between frames.
        # Keep the node cache: only nodes whose inputs changed run again, so a new
        # prompt does not reload models or rebuild engines.
        async with self._frame_lock:
            await self.pipeline.apply_prompts(
                [rendered], skip_warmup=True, clear_node_cache=False
            )
        self.applied = rendered

    def describe(self) -> dict[str, Any]:
        return {
            "workflow": self.workflow_path.name,
            "workflow_sha256": self.workflow_sha256[:12],
            "resolution": f"{self.width}x{self.height}",
            "batch": self.batch,
        }

    async def process(
        self, frames: list[av.VideoFrame], session_id: str = ""
    ) -> list[av.VideoFrame]:
        if self.pipeline is None:
            raise RuntimeError("pipeline not loaded")
        async with self._frame_lock:
            for frame in frames:
                if frame.width != self.width or frame.height != self.height:
                    frame = frame.reformat(width=self.width, height=self.height, format="rgb24")
                await self.pipeline.put_video_frame(frame)
            if not self.pipeline.are_prompts_running():
                await self.pipeline.start_streaming()
            return [await self.pipeline.get_processed_video_frame() for _ in frames]
