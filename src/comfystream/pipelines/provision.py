"""Provision a runner from pipeline manifests: node packs, models, engines.

    comfystream-provision configs/realtime.yaml            # every manifest it references
    comfystream-provision pipelines/streamdiffusion/sd-turbo-controlnet --dry-run

Each step is checked first and skipped when already satisfied, so the command
is safe to re-run (at image build, at container start, or by an operator):

* nodes   the manifest's ComfyUI-Manager snapshot, restored with comfy-cli
          (``comfy node restore-snapshot``) or, without it, ComfyUI-Manager's
          ``cm-cli.py restore-snapshot``. Skipped when every git node pack is
          already checked out at its pinned commit.
* models  ``hf`` entries via huggingface_hub.snapshot_download at the pinned
          revision into HF_HUB_CACHE; ``url`` entries downloaded and checked
          against their SHA256.
* engines TensorRT builds, recorded per GPU compute capability so a different
          GPU arch rebuilds.

Results are written to <workspace>/models/.comfystream/provisioned.json, on the
model volume, so they outlive the container that ran the provisioning.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from comfystream.pipelines.manifest import ManifestError, PipelineManifest, load_manifest

log = logging.getLogger("comfystream.provision")

# On the model volume: provisioning usually runs in a throwaway container.
STATE_FILE = "models/.comfystream/provisioned.json"
CHUNK = 8 * 1024 * 1024


@dataclass
class Step:
    kind: str
    name: str
    done: bool
    detail: str
    action: Callable[[], None] | None = None
    command: list[str] = field(default_factory=list)


@dataclass
class Context:
    workspace: Path
    hf_cache: Path
    state: dict[str, Any]
    compute_capability: str = ""
    python: str = sys.executable
    runner: Callable[..., Any] = subprocess.run


def load_targets(paths: list[str]) -> list[PipelineManifest]:
    """Manifests from manifest paths/dirs and from realtime.yaml ``pipeline:`` entries."""
    manifests: dict[str, PipelineManifest] = {}
    for raw in paths:
        path = Path(raw).resolve()
        found: list[PipelineManifest] = []
        if path.is_file() and path.name != "pipeline.yaml":
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for entry in (document.get("pipelines") or {}).values():
                if isinstance(entry, dict) and entry.get("pipeline"):
                    ref = Path(str(entry["pipeline"]))
                    found.append(load_manifest(ref if ref.is_absolute() else path.parent / ref))
        else:
            found.append(load_manifest(path))
        for manifest in found:
            manifests.setdefault(manifest.id, manifest)
    return list(manifests.values())


def _git_head(path: Path, runner: Callable[..., Any]) -> str:
    if not (path / ".git").exists():
        return ""
    result = runner(
        ["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _repo_dir(url: str) -> str:
    name = url.rstrip("/").rsplit("/", 1)[-1]
    return name[:-4] if name.endswith(".git") else name


DEPENDENCY_FILES = ("requirements.txt", "install.py", "pyproject.toml", "setup.py")


def _checkout_if_deps_unchanged(
    path: Path, head: str, commit: str, runner: Callable[..., Any]
) -> bool:
    """Fetch ``commit`` and check it out when no dependency file differs from ``head``."""
    git = ["git", "-C", str(path)]
    fetched = runner([*git, "fetch", "--quiet", "origin", commit], check=False)
    if fetched.returncode != 0:
        return False
    diff = runner([*git, "diff", "--quiet", head, commit, "--", *DEPENDENCY_FILES], check=False)
    if diff.returncode != 0:  # 1 = dependency files changed; >1 = git error
        return False
    runner([*git, "checkout", "--quiet", commit], check=True)
    log.info(
        "%s: %s -> %s (dependencies unchanged; checkout only)", path.name, head[:7], commit[:7]
    )
    return True


def snapshot_command(ctx: Context, snapshot: Path) -> list[str]:
    """comfy-cli when installed, else ComfyUI-Manager's own cm-cli."""
    comfy = shutil.which("comfy")
    if comfy:
        return [
            comfy,
            f"--workspace={ctx.workspace}",
            "--skip-prompt",
            "node",
            "restore-snapshot",
            str(snapshot),
        ]
    cm_cli = ctx.workspace / "custom_nodes" / "ComfyUI-Manager" / "cm-cli.py"
    return [
        ctx.python,
        str(cm_cli),
        "restore-snapshot",
        str(snapshot),
        "--pip-non-url",
        "--pip-non-local-url",
    ]


def node_steps(manifest: PipelineManifest, ctx: Context) -> list[Step]:
    if manifest.snapshot is None:
        return []
    stale = []
    for url, commit in manifest.custom_nodes().items():
        head = _git_head(ctx.workspace / "custom_nodes" / _repo_dir(url), ctx.runner)
        if head != commit:
            stale.append(f"{_repo_dir(url)} {head[:7] or 'missing'} -> {commit[:7]}")
    command = snapshot_command(ctx, manifest.snapshot)

    def restore() -> None:
        # Fast path: a pack that is installed but on another commit, whose
        # dependency files are identical at both commits, only needs a
        # checkout. Re-running its pip install could replace the runtime's
        # pinned torch/xformers for no benefit.
        pending = {}
        for url, commit in manifest.custom_nodes().items():
            path = ctx.workspace / "custom_nodes" / _repo_dir(url)
            head = _git_head(path, ctx.runner)
            if head == commit:
                continue
            if head and _checkout_if_deps_unchanged(path, head, commit, ctx.runner):
                continue
            pending[url] = commit
        if not pending:
            return
        if not Path(command[0]).exists() and not shutil.which(command[0]):
            raise RuntimeError("neither comfy-cli nor ComfyUI-Manager cm-cli is available")
        if command[1].endswith("cm-cli.py") and not Path(command[1]).exists():
            raise RuntimeError(f"{command[1]} not found; install ComfyUI-Manager or comfy-cli")
        env = {**os.environ, "COMFYUI_PATH": str(ctx.workspace)}
        ctx.runner(command, check=True, cwd=str(ctx.workspace), env=env)
        still = [
            url
            for url, commit in manifest.custom_nodes().items()
            if _git_head(ctx.workspace / "custom_nodes" / _repo_dir(url), ctx.runner) != commit
        ]
        if still:
            raise RuntimeError(f"snapshot restore left {still} off their pinned commits")

    return [
        Step(
            "nodes",
            manifest.snapshot.name,
            not stale,
            "all node packs at pinned commits" if not stale else "; ".join(stale),
            restore,
            command,
        )
    ]


def _hf_snapshot_dir(ctx: Context, repo: str, revision: str, cache: Path | None = None) -> Path:
    root = cache or ctx.hf_cache
    return root / f"models--{repo.replace('/', '--')}" / "snapshots" / revision


def hf_cache_for(manifest: PipelineManifest, ctx: Context) -> Path:
    """The HF cache the pipeline reads at runtime (its realtime env), else the default."""
    env = (manifest.realtime or {}).get("env") or {}
    return Path(env["HF_HUB_CACHE"]) if env.get("HF_HUB_CACHE") else ctx.hf_cache


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _verified(ctx: Context, path: Path, expected: str) -> bool:
    """Hash once per (size, mtime); later runs trust the recorded result."""
    if not path.is_file():
        return False
    stat = path.stat()
    key = str(path)
    cache = ctx.state.setdefault("hashes", {})
    cached = cache.get(key)
    if cached and cached["size"] == stat.st_size and cached["mtime"] == stat.st_mtime:
        return cached["sha256"] == expected
    actual = _sha256(path)
    cache[key] = {"size": stat.st_size, "mtime": stat.st_mtime, "sha256": actual}
    return actual == expected


def download(url: str, target: Path, sha256: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    headers = {"User-Agent": "comfystream-provision"}
    token = os.environ.get("HF_TOKEN") or os.environ.get("HF_API_TOKEN")
    if token and url.startswith("https://huggingface.co/"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                while chunk := response.read(CHUNK):
                    tmp.write(chunk)
                    digest.update(chunk)
            tmp.close()
            if digest.hexdigest() != sha256:
                raise RuntimeError(
                    f"{url}: sha256 {digest.hexdigest()} does not match pinned {sha256}"
                )
            os.replace(tmp.name, target)
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise


def model_steps(manifest: PipelineManifest, ctx: Context) -> list[Step]:
    steps = []
    cache = hf_cache_for(manifest, ctx)
    for model in manifest.models:
        if model.is_hf:
            target = _hf_snapshot_dir(ctx, model.hf_repo, model.hf_revision, cache)
            done = target.is_dir() and any(target.iterdir())

            def fetch(model=model) -> None:
                # A missing cache root usually means its volume is not mounted
                # here; downloading would fill the container and be lost.
                if not cache.is_dir():
                    raise RuntimeError(
                        f"HF cache {cache} does not exist; mount the pipeline's model "
                        f"volume there (or create it) and re-run"
                    )
                from huggingface_hub import snapshot_download

                snapshot_download(
                    repo_id=model.hf_repo,
                    revision=model.hf_revision,
                    allow_patterns=list(model.hf_allow) or None,
                    cache_dir=str(cache),
                )

            steps.append(
                Step(
                    "model", model.name, done, f"hf {model.hf_repo}@{model.hf_revision[:7]}", fetch
                )
            )
        else:
            target = ctx.workspace / model.paths[0]
            done = _verified(ctx, target, model.sha256)
            steps.append(
                Step(
                    "model",
                    model.name,
                    done,
                    f"{model.paths[0]}",
                    lambda model=model, target=target: download(model.url, target, model.sha256),
                )
            )
    return steps


def compute_capability(runner: Callable[..., Any] = subprocess.run) -> str:
    """Compute capability of the first visible GPU, e.g. '8.6' (empty without a GPU)."""
    try:
        result = runner(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[0] if result.returncode == 0 and lines else ""


def engine_steps(manifest: PipelineManifest, ctx: Context) -> list[Step]:
    steps = []
    built = ctx.state.setdefault("engines", {})
    values = manifest.engine_values(ctx.compute_capability)
    for engine in manifest.engines:
        output = engine.output_path(ctx.workspace, **values)
        record = built.get(str(output))
        same_arch = record is None or record.get("compute_capability") == ctx.compute_capability
        done = output.is_file() and same_arch
        detail = output.relative_to(ctx.workspace).as_posix()
        if not ctx.compute_capability:
            detail += " (no GPU visible: built per GPU arch on the target card)"
        if output.is_file() and not same_arch:
            detail += (
                f" (built for sm {record['compute_capability']}, GPU is {ctx.compute_capability})"
            )
        command = engine.command(ctx.workspace, **values)
        if command and command[0] == "python":
            command[0] = ctx.python

        def build(command=command, output=output) -> None:
            if not ctx.compute_capability:
                raise RuntimeError("no GPU visible; TensorRT engines are built per GPU arch")
            output.parent.mkdir(parents=True, exist_ok=True)
            ctx.runner(command, check=True, cwd=str(output.parent))
            if not output.is_file():
                raise RuntimeError(f"engine build finished without writing {output}")
            built[str(output)] = {
                "compute_capability": ctx.compute_capability,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }

        steps.append(Step("engine", engine.name, done, detail, build, command))
    return steps


def plan(manifest: PipelineManifest, ctx: Context, only: set[str] | None = None) -> list[Step]:
    steps: list[Step] = []
    if not only or "nodes" in only:
        steps += node_steps(manifest, ctx)
    if not only or "models" in only:
        steps += model_steps(manifest, ctx)
    if not only or "engines" in only:
        steps += engine_steps(manifest, ctx)
    return steps


def _load_state(workspace: Path) -> dict[str, Any]:
    path = workspace / STATE_FILE
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(workspace: Path, state: dict[str, Any]) -> None:
    path = workspace / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def provision(
    manifests: list[PipelineManifest],
    ctx: Context,
    *,
    dry_run: bool = False,
    only: set[str] | None = None,
    out: Callable[[str], None] = print,
) -> bool:
    """Run every pending step; returns True when all manifests are fully provisioned."""
    ok = True
    for manifest in manifests:
        revision = manifest.revision()
        out(f"{manifest.id} {revision[:19]}")
        failed = False
        for step in plan(manifest, ctx, only):
            mark = "ok  " if step.done else ("plan" if dry_run else "run ")
            out(f"  [{mark}] {step.kind:6} {step.name}: {step.detail}")
            if step.done or dry_run:
                continue
            try:
                step.action()
            except Exception as exc:  # report every manifest, then fail
                failed = True
                out(f"  [FAIL] {step.kind:6} {step.name}: {exc}")
        pending = [step for step in plan(manifest, ctx, only) if not step.done]
        complete = not failed and not pending and not only
        if not dry_run:
            ctx.state.setdefault("pipelines", {})[manifest.id] = {
                "revision": revision,
                "complete": complete,
                "compute_capability": ctx.compute_capability,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            _save_state(ctx.workspace, ctx.state)
        ok = ok and not failed and not pending
    return ok


def is_provisioned(workspace: str | Path, manifest: PipelineManifest) -> bool:
    record = _load_state(Path(workspace)).get("pipelines", {}).get(manifest.id) or {}
    return bool(record.get("complete")) and record.get("revision") == manifest.revision()


def unprovisioned_reason(
    workspace: str | Path, pipeline_id: str, revision: str, state: dict | None = None
) -> str:
    """Why a resolved spec's manifest revision is not provisioned ("" when it is)."""
    state = _load_state(Path(workspace)) if state is None else state
    record = state.get("pipelines", {}).get(pipeline_id)
    if not record:
        return f"{pipeline_id} has never been provisioned"
    if record.get("revision") != revision:
        return (
            f"{pipeline_id} was provisioned at {str(record.get('revision'))[:19]}, "
            f"config wants {revision[:19]}"
        )
    if not record.get("complete"):
        return f"{pipeline_id} provisioning is incomplete"
    return ""


def gate_provisioned(specs: list, workspace: str | Path) -> tuple[list, list[tuple[str, str]]]:
    """Split specs into (registrable, refused) by their manifest's provision state.

    Specs without a manifest (inline realtime.yaml entries) always pass.
    """
    state = _load_state(Path(workspace))
    keep, refused = [], []
    for spec in specs:
        pipeline_id = spec.options.get("pipeline_id")
        revision = spec.options.get("pipeline_revision")
        reason = (
            unprovisioned_reason(workspace, pipeline_id, revision, state) if pipeline_id else ""
        )
        if reason:
            refused.append((spec.name, reason))
        else:
            keep.append(spec)
    return keep, refused


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "targets", nargs="+", help="pipeline.yaml files/dirs or realtime.yaml configs"
    )
    parser.add_argument("--workspace", default=os.environ.get("COMFYUI_PATH", "/workspace/ComfyUI"))
    parser.add_argument(
        "--hf-cache",
        default=os.environ.get("HF_HUB_CACHE", ""),
        help="Hugging Face cache (default: $HF_HUB_CACHE or <workspace>/models)",
    )
    parser.add_argument("--only", default="", help="comma list of nodes,models,engines")
    parser.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    workspace = Path(args.workspace).resolve()
    only = {item.strip() for item in args.only.split(",") if item.strip()} or None
    if only and only - {"nodes", "models", "engines"}:
        parser.error("--only takes nodes, models and/or engines")
    try:
        manifests = load_targets(args.targets)
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    ctx = Context(
        workspace=workspace,
        hf_cache=Path(args.hf_cache or workspace / "models"),
        state=_load_state(workspace),
        compute_capability=compute_capability(),
    )
    ok = provision(manifests, ctx, dry_run=args.dry_run, only=only)
    return 0 if ok or args.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(main())
