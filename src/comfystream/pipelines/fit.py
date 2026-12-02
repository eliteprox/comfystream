"""Which pipelines this machine's GPUs can run, and how many fit at once.

    comfystream-fit configs/realtime.yaml
    comfystream-fit pipelines/streamdiffusion/* --gpus-json gpus.json   # plan for other hardware

A pipeline fits a GPU when the GPU's compute capability and total VRAM meet the
manifest's ``requirements``. For each GPU the tool packs fitting pipelines by
measured VRAM (largest first, leaving ``--headroom`` free) and prints a
``capacity.gpus`` suggestion for realtime.yaml: how many pipelines can stay
loaded on that card at the same time.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any, Callable

import yaml

from comfystream.pipelines.manifest import ManifestError, PipelineManifest
from comfystream.pipelines.provision import load_targets


@dataclass(frozen=True, slots=True)
class Gpu:
    index: int
    uuid: str
    name: str
    vram_mb: int
    compute_capability: tuple[int, int]

    @property
    def sm(self) -> str:
        return f"sm{self.compute_capability[0]}{self.compute_capability[1]}"


def _parse_cc(value: str) -> tuple[int, int]:
    major, _, minor = str(value).strip().partition(".")
    return int(major), int(minor or 0)


def detect_gpus(runner: Callable[..., Any] = subprocess.run) -> list[Gpu]:
    """Visible NVIDIA GPUs via nvidia-smi (no CUDA context, no torch import)."""
    try:
        result = runner(
            [
                "nvidia-smi",
                "--query-gpu=index,uuid,name,memory.total,compute_cap",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    gpus = []
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 5:
            continue
        gpus.append(
            Gpu(int(parts[0]), parts[1], parts[2], int(float(parts[3])), _parse_cc(parts[4]))
        )
    return gpus


def fits(manifest: PipelineManifest, gpu: Gpu) -> tuple[bool, str]:
    req = manifest.requirements
    if gpu.compute_capability < req.min_compute_capability:
        need = ".".join(map(str, req.min_compute_capability))
        return False, f"needs compute capability {need}, {gpu.name} is {gpu.sm}"
    if req.min_vram_mb and gpu.vram_mb < req.min_vram_mb:
        return False, f"needs {req.min_vram_mb} MB, {gpu.name} has {gpu.vram_mb} MB"
    return True, "fits"


def pack(manifests: list[PipelineManifest], gpu: Gpu, headroom_mb: int) -> list[str]:
    """Pipelines that can stay loaded together on ``gpu`` (largest first)."""
    budget = gpu.vram_mb - headroom_mb
    chosen = []
    for manifest in sorted(manifests, key=lambda m: -m.requirements.min_vram_mb):
        need = manifest.requirements.min_vram_mb
        if need and need <= budget and fits(manifest, gpu)[0]:
            chosen.append(manifest.id)
            budget -= need
    return chosen


def report(manifests: list[PipelineManifest], gpus: list[Gpu], headroom_mb: int) -> dict:
    out: dict[str, Any] = {"gpus": [], "pipelines": {}, "suggested_capacity": {"gpus": {}}}
    for gpu in gpus:
        entry = {**asdict(gpu), "sm": gpu.sm, "fits": [], "rejects": {}}
        for manifest in manifests:
            ok, why = fits(manifest, gpu)
            if ok:
                entry["fits"].append(manifest.id)
            else:
                entry["rejects"][manifest.id] = why
        together = pack(manifests, gpu, headroom_mb)
        entry["loaded_together"] = together
        out["gpus"].append(entry)
        if entry["fits"]:
            out["suggested_capacity"]["gpus"][gpu.uuid] = max(1, len(together))
    for manifest in manifests:
        out["pipelines"][manifest.id] = {
            "min_vram_mb": manifest.requirements.min_vram_mb,
            "unmeasured": not manifest.requirements.min_vram_mb,
            "runs_on": [gpu.uuid for gpu in gpus if fits(manifest, gpu)[0]],
        }
    return out


def _print(result: dict) -> None:
    for gpu in result["gpus"]:
        print(f"GPU {gpu['index']} {gpu['name']} ({gpu['sm']}, {gpu['vram_mb']} MB) {gpu['uuid']}")
        for pid in gpu["fits"]:
            print(f"  fits    {pid}")
        for pid, why in gpu["rejects"].items():
            print(f"  no      {pid}: {why}")
        if gpu["loaded_together"]:
            print(f"  together: {', '.join(gpu['loaded_together'])}")
    unmeasured = [pid for pid, info in result["pipelines"].items() if info["unmeasured"]]
    if unmeasured:
        print(f"no measured VRAM (fit by compute capability only): {', '.join(unmeasured)}")
    print("\nsuggested realtime.yaml capacity:")
    print(yaml.safe_dump({"capacity": result["suggested_capacity"]}, sort_keys=False).rstrip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "targets", nargs="+", help="pipeline.yaml files/dirs or realtime.yaml configs"
    )
    parser.add_argument(
        "--gpus-json",
        help="plan for these GPUs instead of detecting "
        "(list of {index, uuid, name, vram_mb, compute_capability: '8.9'})",
    )
    parser.add_argument(
        "--headroom",
        type=int,
        default=1024,
        help="MB left free per GPU when packing (default 1024)",
    )
    parser.add_argument("--json", action="store_true", help="print JSON")
    args = parser.parse_args(argv)
    try:
        manifests = load_targets(args.targets)
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.gpus_json:
        with open(args.gpus_json, encoding="utf-8") as handle:
            raw = json.load(handle)
        gpus = [
            Gpu(
                int(g.get("index", i)),
                str(g.get("uuid", f"GPU-{i}")),
                str(g["name"]),
                int(g["vram_mb"]),
                _parse_cc(g["compute_capability"]),
            )
            for i, g in enumerate(raw)
        ]
    else:
        gpus = detect_gpus()
    if not gpus:
        print("error: no NVIDIA GPU detected (use --gpus-json to plan)", file=sys.stderr)
        return 1
    result = report(manifests, gpus, args.headroom)
    if args.json:
        print(json.dumps(result, indent=2, default=list))
    else:
        _print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
