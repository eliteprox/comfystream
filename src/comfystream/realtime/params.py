"""Per-backend session parameter schemas and deterministic validation.

Callers only ever send these flat parameters (plus presets); the graph or model
wiring behind them stays internal to the backend.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MAX_TEXT_CHARS = 2000
SEED_MAX = 2**31 - 1


@dataclass(frozen=True, slots=True)
class Param:
    kind: type
    description: str
    minimum: float | None = None
    maximum: float | None = None
    allow_empty: bool = False
    max_chars: int | None = None
    choices: tuple[str, ...] | None = None
    # list params: a strictly ascending list of ints, each within minimum..maximum.
    max_items: int | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.kind.__name__, "description": self.description}
        if self.kind is list:
            out["items"] = "int"
            if self.max_items is not None:
                out["max_items"] = self.max_items
        if self.minimum is not None:
            out["minimum"] = self.minimum
        if self.maximum is not None:
            out["maximum"] = self.maximum
        if self.max_chars is not None:
            out["max_chars"] = self.max_chars
        if self.choices is not None:
            out["choices"] = list(self.choices)
        return out


PROMPT = Param(str, "What the visuals should look like.")
NEGATIVE_PROMPT = Param(str, "What to steer away from.", allow_empty=True)
SEED = Param(int, "Noise seed; -1 picks fresh noise every frame.", -1, SEED_MAX)
INPUT_BLEND = Param(float, "Camera weight in the feedback loop (0 = prompt only).", 0.0, 1.0)
H3_PROMPT = Param(str, "What the clip should show.", max_chars=12000)
H3_SEED = Param(int, "Noise seed; -1 picks a fresh seed for the clip.", -1, 2**32 - 1)
H3_RESOLUTION = Param(
    str,
    "Output size. 512x320 is refused on GPUs with 32 GB or less.",
    choices=("448x256", "512x320"),
)
# StreamDiffusion (comfy_workflow pipelines whose sampler accepts them).
T_INDEX_LIST = Param(
    list,
    "Denoising timesteps, ascending. Lower first index = stronger restyle; "
    "e.g. [16, 32] keeps more of the camera, [0, 10, 20, 24] restyles almost fully.",
    0,
    99,
    max_items=4,
)
GUIDANCE_SCALE = Param(float, "Prompt adherence (1.0 for turbo models).", 0.1, 20.0)
DELTA = Param(float, "Virtual residual noise multiplier; higher = more variation.", 0.0, 3.0)
DEPTH_SCALE = Param(float, "Depth ControlNet strength; holds the performer's shape.", 0.0, 1.0)
SOFT_EDGE_SCALE = Param(float, "Soft-edge (HED) ControlNet strength; sharpens faces.", 0.0, 1.0)
COLOR_SCALE = Param(float, "Color ControlNet strength; keeps the room's lighting.", 0.0, 1.0)
PROMPT_TRANSITION_S = Param(
    float, "Seconds to ease (slerp) from the old prompt to a new one; 0 cuts.", 0.0, 10.0
)

FFMPEG_HEIGHT = Param(int, "Output height in pixels. Width follows the frame.", 144, 2160)
FFMPEG_ROTATION = Param(int, "Clockwise rotation. 0, 90, 180, or 270.", 0, 270)
FFMPEG_FLIP = Param(str, "Mirror the frame.", choices=("none", "horizontal", "vertical"))

PARAM_SCHEMAS: dict[str, dict[str, Param]] = {
    "flux_klein": {
        "prompt": PROMPT,
        "seed": SEED,
        "input_blend": INPUT_BLEND,
    },
    "comfy_workflow": {
        "prompt": PROMPT,
        "negative_prompt": NEGATIVE_PROMPT,
    },
    # Not a backend: StreamDiffusion params a comfy_workflow opts into via options.params.
    "streamdiffusion": {
        "t_index_list": T_INDEX_LIST,
        "guidance_scale": GUIDANCE_SCALE,
        "delta": DELTA,
        "depth_scale": DEPTH_SCALE,
        "soft_edge_scale": SOFT_EDGE_SCALE,
        "color_scale": COLOR_SCALE,
        "prompt_transition_s": PROMPT_TRANSITION_S,
    },
    "h3_clip": {
        "prompt": H3_PROMPT,
        "seed": H3_SEED,
        "resolution": H3_RESOLUTION,
    },
    "ffmpeg_filter": {
        "height": FFMPEG_HEIGHT,
        "rotation": FFMPEG_ROTATION,
        "flip": FFMPEG_FLIP,
    },
}


class ParamError(ValueError):
    def __init__(self, code: str, field: str, message: str):
        super().__init__(message)
        self.code = code
        self.field = field
        self.message = message


def _coerce_index_list(name: str, param: Param, value: Any) -> list[int]:
    if isinstance(value, str):
        parts = [part.strip() for part in value.strip().strip("[]").split(",")]
        try:
            value = [int(part) for part in parts if part]
        except ValueError:
            raise ParamError(
                "invalid_param", name, f"{name} must be a list of integers"
            ) from None
    if not isinstance(value, (list, tuple)) or not value:
        raise ParamError("invalid_param", name, f"{name} must be a non-empty list of integers")
    items: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or (
            isinstance(item, float) and not item.is_integer()
        ):
            raise ParamError("invalid_param", name, f"{name} must be a list of integers")
        item = int(item)
        if param.minimum is not None and item < param.minimum:
            raise ParamError("invalid_param", name, f"{name} items must be >= {param.minimum}")
        if param.maximum is not None and item > param.maximum:
            raise ParamError("invalid_param", name, f"{name} items must be <= {param.maximum}")
        items.append(item)
    if param.max_items is not None and len(items) > param.max_items:
        raise ParamError(
            "invalid_param", name, f"{name} must have at most {param.max_items} items"
        )
    if any(later <= earlier for earlier, later in zip(items, items[1:])):
        raise ParamError("invalid_param", name, f"{name} must be strictly ascending")
    return items


def _coerce(name: str, param: Param, value: Any) -> Any:
    if param.kind is list:
        return _coerce_index_list(name, param, value)
    if param.kind is str:
        if not isinstance(value, str):
            raise ParamError("invalid_param", name, f"{name} must be a string")
        value = value.strip()
        if not value and not param.allow_empty:
            raise ParamError("invalid_param", name, f"{name} must not be empty")
        limit = param.max_chars if param.max_chars is not None else MAX_TEXT_CHARS
        if len(value) > limit:
            raise ParamError(
                "invalid_param", name, f"{name} must be at most {limit} characters"
            )
        if param.choices is not None and value not in param.choices:
            raise ParamError(
                "invalid_param", name, f"{name} must be one of {list(param.choices)}"
            )
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParamError("invalid_param", name, f"{name} must be a number")
    if param.kind is int:
        if isinstance(value, float) and not value.is_integer():
            raise ParamError("invalid_param", name, f"{name} must be an integer")
        value = int(value)
    else:
        value = float(value)
    if param.minimum is not None and value < param.minimum:
        raise ParamError("invalid_param", name, f"{name} must be >= {param.minimum}")
    if param.maximum is not None and value > param.maximum:
        raise ParamError("invalid_param", name, f"{name} must be <= {param.maximum}")
    return value


KINDS = {"str": str, "int": int, "float": float, "list": list}
PARAM_FIELDS = {"type", "description", "minimum", "maximum", "allow_empty", "max_chars",
                "choices", "max_items"}


def params_from_json(raw: Any) -> dict[str, Param]:
    """Pipeline-defined params (``options.param_schema``): name -> {type, description, ...}.

    ``list`` params are ascending int lists (minimum/maximum bound each item).
    Raises ParamError on a malformed definition.
    """
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ParamError("invalid_schema", "param_schema", "param_schema must be a mapping")
    out: dict[str, Param] = {}
    for name, spec in raw.items():
        name = str(name)
        if not isinstance(spec, dict):
            raise ParamError("invalid_schema", name, f"{name}: definition must be a mapping")
        unknown = set(spec) - PARAM_FIELDS
        if unknown:
            raise ParamError("invalid_schema", name, f"{name}: unknown fields {sorted(unknown)}")
        kind = KINDS.get(str(spec.get("type", "")))
        if kind is None:
            raise ParamError("invalid_schema", name, f"{name}: type must be one of {sorted(KINDS)}")
        description = str(spec.get("description", "")).strip()
        if not description:
            raise ParamError("invalid_schema", name, f"{name}: description is required")
        choices = spec.get("choices")
        out[name] = Param(
            kind,
            description,
            minimum=spec.get("minimum"),
            maximum=spec.get("maximum"),
            allow_empty=bool(spec.get("allow_empty", False)),
            max_chars=spec.get("max_chars"),
            choices=tuple(str(item) for item in choices) if choices else None,
            max_items=spec.get("max_items"),
        )
    return out


def schema_for(
    backend: str, names: list[str] | None = None, extra: dict[str, Param] | None = None
) -> dict[str, Param]:
    """Params a workflow accepts. ``names`` overrides the backend default.

    ``extra`` holds the pipeline's own definitions (from options.param_schema);
    they win over the shared catalog for this pipeline only.
    """
    if not names:
        return {**PARAM_SCHEMAS[backend], **(extra or {})}
    catalog: dict[str, Param] = {}
    for schema in PARAM_SCHEMAS.values():
        catalog.update(schema)
    # The backend's own definition wins when names are shared (prompt length differs).
    catalog.update(PARAM_SCHEMAS[backend])
    catalog.update(extra or {})
    missing = [name for name in names if name not in catalog]
    if missing:
        raise ParamError(
            "unsupported_param",
            missing[0],
            f"unknown params {missing}; known: {sorted(catalog)}",
        )
    return {name: catalog[name] for name in names}


def validate_params(
    backend: str,
    raw: dict[str, Any],
    names: list[str] | None = None,
    extra: dict[str, Param] | None = None,
) -> dict[str, Any]:
    """Return the validated params, rejecting names the backend does not accept."""
    schema = schema_for(backend, names, extra)
    out: dict[str, Any] = {}
    for name, value in raw.items():
        param = schema.get(name)
        if param is None:
            raise ParamError(
                "unsupported_param",
                name,
                f"{name} is not supported; accepted params: {sorted(schema)}",
            )
        out[name] = _coerce(name, param, value)
    return out


def schema_json(
    backend: str, names: list[str] | None = None, extra: dict[str, Param] | None = None
) -> dict[str, Any]:
    return {name: param.to_json() for name, param in schema_for(backend, names, extra).items()}


def spec_params(options: dict[str, Any]) -> tuple[list[str] | None, dict[str, Param]]:
    """(names, extra) for a pipeline spec's options."""
    names = options.get("params")
    return (names if isinstance(names, list) else None), params_from_json(
        options.get("param_schema")
    )
