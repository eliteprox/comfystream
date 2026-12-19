"""Pipeline manifests: what a workflow needs, in formats ComfyUI tooling already reads.

A manifest is ``pipeline.yaml`` next to its files:

```yaml
id: streamdiffusion.sd-turbo-controlnet
version: 1
kind: realtime
workflow: workflow-api.json         # API-format ComfyUI workflow
snapshot: snapshot.yaml             # ComfyUI-Manager snapshot (save-snapshot format)
models:                             # comfy-lock.yaml ``models`` entries ...
  - model: depth-anything-v2-vitb-onnx
    url: https://huggingface.co/<repo>/resolve/<sha>/<file>
    paths: [{path: models/tensorrt/depth-anything/x.onnx}]
    hashes: [{hash: <sha256>, type: SHA256}]
  - model: sd-turbo                 # ... plus ``hf`` for diffusers snapshots
    hf: {repo: stabilityai/sd-turbo, revision: <sha>, allow: ["*.json", ...]}
x-comfystream:
  env_group: streamdiffusion        # isolated interpreter the pipeline runs in
  requirements: {min_vram_mb: 8000, min_compute_capability: "8.6"}
  engines:                          # TensorRT builds, keyed per GPU arch
    - name: depth-anything
      output: models/tensorrt/depth-anything/x-fp16.engine
      run: [python, custom_nodes/<pack>/export_trt.py, --trt-path, "{output}"]
  realtime: {backend: comfy_workflow, model: ..., options: {...}, presets: {...}}
```

Relative ``workflow``/``snapshot`` paths resolve against the manifest's folder;
model ``paths`` and engine ``output`` resolve against the ComfyUI workspace.
The revision hash covers everything that changes behaviour (workflow bytes,
node commits, model pins, engine recipes, realtime options) and nothing
operational (ports, prices, GPUs), so it identifies a deployable pipeline.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

MANIFEST_VERSION = 1
KINDS = ("realtime", "capability")
HASH_TYPES = ("SHA256",)
SHA1 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
TOP_KEYS = {
    "id",
    "version",
    "kind",
    "description",
    "workflow",
    "snapshot",
    "models",
    "x-comfystream",
}
EXT_KEYS = {"env_group", "requirements", "engines", "realtime"}
REALTIME_KEYS = {
    "backend",
    "model",
    "cold_start_s",
    "options",
    "presets",
    "env",
    "fallback_after_s",
    "session_idle_timeout_s",
}


ENGINE_PLACEHOLDERS = {"sm", "workflow_sha", "id", "workspace", "workflow", "output"}


class ManifestError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ModelEntry:
    """One model: a single file (``url``) or a Hugging Face snapshot (``hf``)."""

    name: str
    url: str = ""
    paths: tuple[str, ...] = ()
    sha256: str = ""
    hf_repo: str = ""
    hf_revision: str = ""
    hf_allow: tuple[str, ...] = ()
    type: str = ""

    @property
    def is_hf(self) -> bool:
        return bool(self.hf_repo)

    def pin(self) -> dict[str, Any]:
        if self.is_hf:
            return {"hf": self.hf_repo, "revision": self.hf_revision, "allow": list(self.hf_allow)}
        return {"url": self.url, "paths": list(self.paths), "sha256": self.sha256}


@dataclass(frozen=True, slots=True)
class EngineStep:
    """A TensorRT build.

    ``output`` and ``run`` may use {sm} (e.g. sm89: engines are per GPU arch),
    {workflow_sha} (first 12 hex of the workflow's sha256) and {id}; ``run``
    may also use {output}, {workspace} and {workflow} (absolute paths).
    """

    name: str
    output: str
    run: tuple[str, ...]
    inputs: tuple[str, ...] = ()

    def output_path(self, workspace: Path, **values: str) -> Path:
        return workspace / self.output.format(**values)

    def command(self, workspace: Path, **values: str) -> list[str]:
        values = {
            **values,
            "workspace": str(workspace),
            "output": str(self.output_path(workspace, **values)),
        }
        return [part.format(**values) for part in self.run]


@dataclass(frozen=True, slots=True)
class Requirements:
    min_vram_mb: int = 0
    min_compute_capability: tuple[int, int] = (0, 0)


@dataclass(frozen=True, slots=True)
class PipelineManifest:
    id: str
    kind: str
    root: Path
    workflow: Path
    snapshot: Path | None
    models: tuple[ModelEntry, ...]
    env_group: str
    requirements: Requirements
    engines: tuple[EngineStep, ...]
    realtime: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    def snapshot_data(self) -> dict[str, Any]:
        if self.snapshot is None:
            return {}
        return yaml.safe_load(self.snapshot.read_text(encoding="utf-8")) or {}

    def workflow_sha(self) -> str:
        return hashlib.sha256(self.workflow.read_bytes()).hexdigest()

    def engine_values(self, compute_capability: str) -> dict[str, str]:
        """Placeholder values for engine steps on a GPU of ``compute_capability``."""
        sm = "sm" + compute_capability.replace(".", "") if compute_capability else "sm"
        return {
            "sm": sm,
            "workflow_sha": self.workflow_sha()[:12],
            "id": self.id,
            "workflow": str(self.workflow),
        }

    def custom_nodes(self) -> dict[str, str]:
        """Git node packs the snapshot pins: url -> commit."""
        nodes = self.snapshot_data().get("git_custom_nodes") or {}
        return {
            str(url): str(entry.get("hash", ""))
            for url, entry in nodes.items()
            if not entry.get("disabled")
        }

    def revision(self) -> str:
        """sha256 over the behaviour-defining content, as ``sha256:<hex>``."""
        workflow_sha = hashlib.sha256(self.workflow.read_bytes()).hexdigest()
        snapshot = self.snapshot_data()
        payload = {
            "id": self.id,
            "workflow": workflow_sha,
            "comfyui": snapshot.get("comfyui", ""),
            "nodes": self.custom_nodes(),
            "cnr_nodes": snapshot.get("cnr_custom_nodes") or {},
            "pips": snapshot.get("pips") or {},
            "models": [model.pin() for model in self.models],
            "engines": [[e.name, e.output, list(e.run)] for e in self.engines],
            "realtime": self.realtime,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def realtime_entry(self) -> dict[str, Any]:
        """Defaults a realtime.yaml entry inherits from this manifest."""
        if self.kind != "realtime":
            raise ManifestError(f"{self.id}: kind {self.kind!r} is not a realtime pipeline")
        realtime = json.loads(json.dumps(self.realtime))
        options = dict(realtime.pop("options", {}) or {})
        options["workflow"] = str(self.workflow)
        options["pipeline_id"] = self.id
        options["pipeline_revision"] = self.revision()
        entry = {key: value for key, value in realtime.items() if value is not None}
        entry["options"] = options
        return entry


def _require(cond: bool, where: str, message: str) -> None:
    if not cond:
        raise ManifestError(f"{where}: {message}")


def _parse_model(where: str, raw: Any) -> ModelEntry:
    _require(isinstance(raw, dict), where, "model entry must be a mapping")
    name = str(raw.get("model", "")).strip()
    _require(bool(name), where, "model entry needs a 'model' name")
    where = f"{where} {name}"
    hf = raw.get("hf")
    if hf is not None:
        _require(isinstance(hf, dict) and hf.get("repo"), where, "hf needs a repo")
        revision = hf.get("revision", "")
        _require(isinstance(revision, str), where, "quote hf.revision so YAML keeps it a string")
        _require(bool(SHA1.match(revision)), where, "hf.revision must be a 40-char commit sha")
        allow = hf.get("allow") or []
        _require(isinstance(allow, list), where, "hf.allow must be a list of patterns")
        _require("url" not in raw, where, "use either url or hf, not both")
        return ModelEntry(
            name=name,
            hf_repo=str(hf["repo"]),
            hf_revision=revision,
            hf_allow=tuple(str(item) for item in allow),
            type=str(raw.get("type", "")),
        )
    url = str(raw.get("url", ""))
    _require(url.startswith("https://"), where, "url must be https")
    paths = raw.get("paths") or []
    _require(
        isinstance(paths, list)
        and len(paths) == 1
        and isinstance(paths[0], dict)
        and paths[0].get("path"),
        where,
        "paths must hold exactly one {path: ...}",
    )
    path = str(paths[0]["path"])
    _require(
        not PureWindowsPath(path).anchor and ".." not in PureWindowsPath(path).parts,
        where,
        "path must be relative to the ComfyUI workspace",
    )
    hashes = raw.get("hashes") or []
    sha = ""
    for entry in hashes:
        if isinstance(entry, dict) and str(entry.get("type", "")).upper() == "SHA256":
            _require(
                isinstance(entry.get("hash"), str),
                where,
                "quote the SHA256 hash so YAML keeps it a string",
            )
            sha = entry["hash"].lower()
    _require(bool(SHA256.match(sha)), where, "hashes needs a SHA256 entry")
    return ModelEntry(name=name, url=url, paths=(path,), sha256=sha, type=str(raw.get("type", "")))


def _parse_engine(where: str, raw: Any) -> EngineStep:
    _require(isinstance(raw, dict), where, "engine entry must be a mapping")
    name = str(raw.get("name", ""))
    output = str(raw.get("output", ""))
    run = raw.get("run")
    _require(bool(name) and bool(output), where, "engine needs name and output")
    _require(
        isinstance(run, list) and run and all(isinstance(p, str) for p in run),
        f"{where} {name}",
        "run must be a non-empty list of strings",
    )
    _require(
        not PureWindowsPath(output).anchor and ".." not in PureWindowsPath(output).parts,
        f"{where} {name}",
        "output must be relative to the ComfyUI workspace",
    )
    for part in (output, *run):
        try:
            part.format(**{key: "x" for key in ENGINE_PLACEHOLDERS})
        except (KeyError, IndexError, ValueError) as exc:
            raise ManifestError(
                f"{where} {name}: unknown placeholder {exc} in {part!r}; "
                f"use {sorted(ENGINE_PLACEHOLDERS)}"
            ) from None
    inputs = raw.get("inputs") or []
    return EngineStep(
        name=name, output=output, run=tuple(run), inputs=tuple(str(item) for item in inputs)
    )


def _parse_cc(where: str, raw: Any) -> tuple[int, int]:
    if raw in (None, ""):
        return (0, 0)
    match = re.match(r"^(\d+)\.(\d+)$", str(raw))
    _require(match is not None, where, "min_compute_capability must look like '8.6'")
    return int(match.group(1)), int(match.group(2))


def _todos(value: Any, where: str = "") -> list[str]:
    """Paths of draft placeholders ("TODO") left in a parsed YAML document."""
    if isinstance(value, dict):
        return [hit for key, item in value.items() for hit in _todos(item, f"{where}.{key}")]
    if isinstance(value, list):
        return [hit for i, item in enumerate(value) for hit in _todos(item, f"{where}[{i}]")]
    return [where.lstrip(".")] if isinstance(value, str) and "TODO" in value else []


def load_manifest(path: str | Path) -> PipelineManifest:
    path = Path(path).resolve()
    if path.is_dir():
        path = path / "pipeline.yaml"
    where = str(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(f"{where}: {exc}") from exc
    _require(isinstance(raw, dict), where, "manifest must be a mapping")
    todos = _todos(raw)
    _require(not todos, where, f"draft still has TODO at {', '.join(todos[:5])}")
    unknown = set(raw) - TOP_KEYS
    _require(not unknown, where, f"unknown keys {sorted(unknown)}")
    _require(raw.get("version") == MANIFEST_VERSION, where, f"version must be {MANIFEST_VERSION}")
    manifest_id = str(raw.get("id", ""))
    _require(
        bool(re.match(r"^[a-z0-9][a-z0-9._-]*$", manifest_id)),
        where,
        "id must be lowercase letters, digits, '.', '_' or '-'",
    )
    kind = raw.get("kind", "realtime")
    _require(kind in KINDS, where, f"kind must be one of {list(KINDS)}")
    root = path.parent
    workflow = (root / str(raw.get("workflow", ""))).resolve()
    _require(workflow.is_file(), where, f"workflow {workflow} not found")
    snapshot = None
    if raw.get("snapshot"):
        snapshot = (root / str(raw["snapshot"])).resolve()
        _require(snapshot.is_file(), where, f"snapshot {snapshot} not found")
        todos = _todos(yaml.safe_load(snapshot.read_text(encoding="utf-8")) or {})
        _require(not todos, where, f"snapshot still has TODO at {', '.join(todos[:5])}")
    models = tuple(_parse_model(f"{where} models", item) for item in raw.get("models") or [])
    names = [model.name for model in models]
    _require(len(set(names)) == len(names), where, "model names must be unique")
    ext = raw.get("x-comfystream") or {}
    _require(isinstance(ext, dict), where, "x-comfystream must be a mapping")
    unknown = set(ext) - EXT_KEYS
    _require(not unknown, where, f"x-comfystream unknown keys {sorted(unknown)}")
    req = ext.get("requirements") or {}
    requirements = Requirements(
        min_vram_mb=int(req.get("min_vram_mb", 0)),
        min_compute_capability=_parse_cc(where, req.get("min_compute_capability")),
    )
    engines = tuple(_parse_engine(f"{where} engines", item) for item in ext.get("engines") or [])
    realtime = ext.get("realtime") or {}
    _require(isinstance(realtime, dict), where, "realtime must be a mapping")
    unknown = set(realtime) - REALTIME_KEYS
    _require(not unknown, where, f"realtime unknown keys {sorted(unknown)}")
    if kind == "realtime":
        _require(bool(realtime.get("backend")), where, "realtime.backend is required")
    return PipelineManifest(
        id=manifest_id,
        kind=kind,
        root=root,
        workflow=workflow,
        snapshot=snapshot,
        models=models,
        env_group=str(ext.get("env_group", "")),
        requirements=requirements,
        engines=engines,
        realtime=realtime,
        description=str(raw.get("description", "")),
    )
