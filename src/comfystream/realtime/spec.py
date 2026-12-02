"""Realtime pipeline specs: one isolated worker process per configured pipeline."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal

import yaml

from comfystream.realtime.capacity import WarmCapacity, parse_capacity
from comfystream.realtime.params import ParamError, params_from_json, validate_params

WarmPolicy = Literal["warm", "cold"]
BACKENDS = {
    "flux_klein": "comfystream.realtime.flux_klein_backend:FluxKleinBackend",
    "comfy_workflow": "comfystream.realtime.comfy_backend:ComfyWorkflowBackend",
    "h3_clip": "comfystream.realtime.h3_backend:H3ClipBackend",
    "ffmpeg_filter": "comfystream.realtime.ffmpeg_backend:FfmpegWorkflowBackend",
}
# Concurrent sessions a backend keeps isolated (prompt, seed, feedback frame) on
# one loaded model. A pipeline's capacity may not exceed its backend's limit.
SESSION_LIMITS = {
    "flux_klein": 1,
    "comfy_workflow": 1,
    "h3_clip": 1,
    "ffmpeg_filter": 1,
}
# Discovery inputs/outputs. Transform backends take a video stream; generators
# take text and publish their own media.
BACKEND_IO = {
    "flux_klein": (["video"], ["video"]),
    "comfy_workflow": (["video"], ["video"]),
    "h3_clip": (["text"], ["video", "audio"]),
    "ffmpeg_filter": (["video"], ["video"]),
}
METADATA_LIMIT_BYTES = 1024
SURFACES = ("stream", "update", "pause", "resume", "stop", "session", "status", "stats")
DEFAULT_FALLBACK = "default"
# Built-in fallback that holds the session's last generated frame.
LAST_FRAME_FALLBACK = "last"
HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def runtime_version() -> str:
    try:
        return f"comfystream/{version('comfystream')}"
    except PackageNotFoundError:
        return "comfystream/unknown"


class RealtimeSpecError(ValueError):
    """Raised when the realtime pipeline config is invalid."""


@dataclass(frozen=True, slots=True)
class SingleShotSpec:
    """Optional one-clip route served by the same worker process as the stream."""

    app: str
    price: float = 0.0
    currency: str = "usd"
    unit: str = "fixed"
    label: str = ""


@dataclass(frozen=True, slots=True)
class RealtimePipelineSpec:
    name: str
    app: str
    backend: str
    port: int
    gpu: str = ""
    policy: WarmPolicy = "warm"
    idle_unload_s: float = 0.0
    python: str = ""
    price: float = 0.0
    currency: str = "usd"
    unit: str = "hour"
    capacity: int = 1
    label: str = ""
    model: str = ""
    cold_start_s: float = 0.0
    session_idle_timeout_s: float = 15.0
    fallback_after_s: float = 2.0
    presets: dict[str, dict[str, Any]] = field(default_factory=dict)
    fallbacks: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    single_shot: SingleShotSpec | None = None

    @property
    def backend_path(self) -> str:
        return BACKENDS[self.backend]

    def metadata(self) -> str:
        inputs, outputs = BACKEND_IO[self.backend]
        payload = json.dumps(
            {
                "pipeline": self.name,
                "backend": self.backend,
                "model": self.model,
                "runtime": runtime_version(),
                "policy": self.policy,
                "cold_start_s": self.cold_start_s,
                "inputs": inputs,
                "outputs": outputs,
                "streaming": True,
                "presets": sorted(self.presets),
                "surfaces": list(SURFACES),
            },
            separators=(",", ":"),
        )
        if len(payload.encode("utf-8")) > METADATA_LIMIT_BYTES:
            raise RealtimeSpecError(
                f"{self.name}: registration metadata exceeds {METADATA_LIMIT_BYTES} bytes"
            )
        return payload

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RealtimePipelineSpec":
        raw = dict(data)
        shot = raw.get("single_shot")
        if isinstance(shot, dict):
            raw["single_shot"] = SingleShotSpec(**shot)
        return cls(**raw)


def _parse_spec(name: str, raw: Any) -> RealtimePipelineSpec:
    if not isinstance(raw, dict):
        raise RealtimeSpecError(f"{name}: pipeline entry must be a mapping")
    known = set(RealtimePipelineSpec.__dataclass_fields__) - {"name"}
    unknown = set(raw) - known
    if unknown:
        raise RealtimeSpecError(f"{name}: unknown keys {sorted(unknown)}")
    for key in ("app", "backend", "port"):
        if key not in raw:
            raise RealtimeSpecError(f"{name}: missing required key {key!r}")
    if raw["backend"] not in BACKENDS:
        raise RealtimeSpecError(f"{name}: backend must be one of {sorted(BACKENDS)}")
    policy = raw.get("policy", "warm")
    if policy not in ("warm", "cold"):
        raise RealtimeSpecError(f"{name}: policy must be 'warm' or 'cold'")
    capacity = int(raw.get("capacity", 1))
    limit = SESSION_LIMITS[raw["backend"]]
    if not 1 <= capacity <= limit:
        raise RealtimeSpecError(
            f"{name}: backend {raw['backend']} isolates up to {limit} sessions; "
            f"capacity must be 1..{limit}"
        )
    spec = RealtimePipelineSpec(
        name=name,
        app=str(raw["app"]),
        backend=str(raw["backend"]),
        port=int(raw["port"]),
        gpu=str(raw.get("gpu", "")),
        policy=policy,
        idle_unload_s=float(raw.get("idle_unload_s", 0.0)),
        python=str(raw.get("python", "")),
        price=float(raw.get("price", 0.0)),
        currency=str(raw.get("currency", "usd")),
        unit=str(raw.get("unit", "hour")),
        capacity=capacity,
        label=str(raw.get("label", name)),
        model=str(raw.get("model", "")),
        cold_start_s=float(raw.get("cold_start_s", 0.0)),
        session_idle_timeout_s=float(raw.get("session_idle_timeout_s", 15.0)),
        fallback_after_s=float(raw.get("fallback_after_s", 2.0)),
        presets=_parse_presets(
            name,
            str(raw["backend"]),
            raw.get("presets") or {},
            _param_names(raw),
            _param_schema(name, raw),
        ),
        fallbacks=_parse_fallbacks(name, raw.get("fallbacks") or {}),
        env={str(key): str(value) for key, value in (raw.get("env") or {}).items()},
        options=dict(raw.get("options") or {}),
        single_shot=_parse_single_shot(name, raw.get("single_shot")),
    )
    spec.metadata()
    return spec


def _parse_single_shot(name: str, raw: Any) -> SingleShotSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RealtimeSpecError(f"{name}: single_shot must be a mapping")
    known = set(SingleShotSpec.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise RealtimeSpecError(f"{name}: single_shot unknown keys {sorted(unknown)}")
    if "app" not in raw:
        raise RealtimeSpecError(f"{name}: single_shot missing required key 'app'")
    return SingleShotSpec(
        app=str(raw["app"]),
        price=float(raw.get("price", 0.0)),
        currency=str(raw.get("currency", "usd")),
        unit=str(raw.get("unit", "fixed")),
        label=str(raw.get("label", raw["app"])),
    )


def _param_names(raw: dict[str, Any]) -> list[str] | None:
    options = raw.get("options") or {}
    if not isinstance(options, dict) or not options.get("params"):
        return None
    names = options["params"]
    if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
        raise RealtimeSpecError("options.params must be a list of parameter names")
    return [str(item) for item in names]


def _param_schema(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    options = raw.get("options") or {}
    try:
        return params_from_json(options.get("param_schema") if isinstance(options, dict) else None)
    except ParamError as exc:
        raise RealtimeSpecError(f"{name}: options.param_schema: {exc.message}") from exc


def _parse_presets(
    name: str,
    backend: str,
    raw: Any,
    names: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise RealtimeSpecError(f"{name}: presets must map preset name -> params")
    presets: dict[str, dict[str, Any]] = {}
    for preset, params in raw.items():
        if not isinstance(params, dict) or not params:
            raise RealtimeSpecError(f"{name}: preset {preset!r} must be a non-empty mapping")
        try:
            presets[str(preset)] = validate_params(backend, params, names, extra)
        except ParamError as exc:
            raise RealtimeSpecError(f"{name}: preset {preset!r}: {exc.message}") from exc
    return presets


def _parse_fallbacks(name: str, raw: Any) -> dict[str, str]:
    """Fallback visuals by name: an image path or a ``#rrggbb`` slate color."""
    if not isinstance(raw, dict):
        raise RealtimeSpecError(f"{name}: fallbacks must map fallback name -> image or color")
    fallbacks = {str(key): str(value) for key, value in raw.items()}
    if LAST_FRAME_FALLBACK in fallbacks:
        raise RealtimeSpecError(f"{name}: fallback name {LAST_FRAME_FALLBACK!r} is built in")
    for key, value in fallbacks.items():
        if value == LAST_FRAME_FALLBACK:
            continue
        if not HEX_COLOR.match(value) and not Path(value).suffix:
            raise RealtimeSpecError(
                f"{name}: fallback {key!r} must be an image path, a #rrggbb color, "
                f"or {LAST_FRAME_FALLBACK!r}"
            )
    return fallbacks


# Operator fields a realtime.yaml entry keeps when it references a manifest.
MERGED_MAPPINGS = ("options", "env", "presets")


def _resolve_pipeline(name: str, raw: Any, base: Path) -> Any:
    """Expand ``pipeline: <manifest>`` into the manifest's realtime defaults.

    The manifest owns what the pipeline is (workflow, model, params, presets);
    the entry keeps where and how it runs (app, port, gpu, policy, capacity,
    price). Entry values win; options, env and presets merge key by key.
    """
    if not isinstance(raw, dict) or "pipeline" not in raw:
        return raw
    from comfystream.pipelines.manifest import ManifestError, load_manifest

    entry = dict(raw)
    reference = Path(str(entry.pop("pipeline")))
    try:
        manifest = load_manifest(reference if reference.is_absolute() else base / reference)
        merged = manifest.realtime_entry()
    except ManifestError as exc:
        raise RealtimeSpecError(f"{name}: {exc}") from exc
    for key in MERGED_MAPPINGS:
        if key in entry and not isinstance(entry[key], dict):
            raise RealtimeSpecError(f"{name}: {key} must be a mapping")
        merged[key] = {**(merged.get(key) or {}), **(entry.pop(key, None) or {})}
    merged.update(entry)
    if not merged.get("python") and manifest.env_group:
        env_root = os.environ.get("COMFYSTREAM_ENV_ROOT", "")
        interpreter = Path(env_root) / manifest.env_group / "bin" / "python"
        if env_root and interpreter.exists():
            merged["python"] = str(interpreter)
    return merged


def load_realtime_config(path: str | Path) -> tuple[list[RealtimePipelineSpec], WarmCapacity]:
    """Load pipeline specs and the operator capacity policy from one file."""
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise RealtimeSpecError(f"{path}: document must be a mapping")
    pipelines = document.get("pipelines")
    if not isinstance(pipelines, dict) or not pipelines:
        raise RealtimeSpecError(f"{path}: expected a non-empty 'pipelines' mapping")
    base = Path(path).resolve().parent
    specs = [
        _parse_spec(str(name), _resolve_pipeline(str(name), raw, base))
        for name, raw in pipelines.items()
    ]
    ports = [spec.port for spec in specs]
    if len(set(ports)) != len(ports):
        raise RealtimeSpecError(f"{path}: pipeline ports must be unique")
    apps = [spec.app for spec in specs]
    apps.extend(spec.single_shot.app for spec in specs if spec.single_shot is not None)
    if len(set(apps)) != len(apps):
        raise RealtimeSpecError(f"{path}: pipeline app ids must be unique")
    return specs, parse_capacity(document.get("capacity"), {spec.name for spec in specs})


def load_realtime_specs(path: str | Path) -> list[RealtimePipelineSpec]:
    specs, _capacity = load_realtime_config(path)
    return specs
