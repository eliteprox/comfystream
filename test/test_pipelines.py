"""Pipeline manifests, realtime.yaml resolution, provisioning and hardware fit."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from comfystream.pipelines import fit as fit_module
from comfystream.pipelines import provision as provision_module
from comfystream.pipelines.manifest import ManifestError, load_manifest
from comfystream.realtime.spec import RealtimeSpecError, load_realtime_config

REPO = Path(__file__).resolve().parents[1]
SD_CN = REPO / "pipelines" / "streamdiffusion" / "sd-turbo-controlnet"


def _manifest_dir(tmp_path: Path, body: str, *, workflow: str = '{"1": {}}') -> Path:
    root = tmp_path / "pipe"
    root.mkdir(exist_ok=True)
    (root / "workflow.json").write_text(workflow)
    (root / "snapshot.yaml").write_text(
        textwrap.dedent(
            """
            comfyui: abc
            git_custom_nodes:
              https://github.com/example/Node-Pack.git: {hash: 1111111111111111111111111111111111111111, disabled: false}
              https://github.com/example/Old-Pack: {hash: 2222222222222222222222222222222222222222, disabled: true}
            """
        )
    )
    (root / "pipeline.yaml").write_text(textwrap.dedent(body))
    return root


MINIMAL = """
id: test.pipe
version: 1
kind: realtime
workflow: workflow.json
snapshot: snapshot.yaml
models:
  - model: weights
    url: https://example.com/w.bin
    paths: [{path: models/checkpoints/w.bin}]
    hashes: [{hash: "%s", type: SHA256}]
  - model: snap
    hf: {repo: org/repo, revision: "3333333333333333333333333333333333333333"}
x-comfystream:
  env_group: group
  requirements: {min_vram_mb: 8000, min_compute_capability: "8.6"}
  engines:
    - name: eng
      output: models/tensorrt/eng.engine
      run: [python, "{workspace}/build.py", --out, "{output}"]
  realtime:
    backend: comfy_workflow
    model: org/repo
    cold_start_s: 12
    presets: {a: {prompt: from manifest}, b: {prompt: also manifest}}
    options: {prompt_nodes: ["1"], width: 256, height: 256}
"""
PAYLOAD = b"model-bytes"
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()


def test_repo_manifest_loads_and_pins_everything():
    manifest = load_manifest(SD_CN)
    assert manifest.id == "streamdiffusion.sd-turbo-controlnet"
    assert manifest.workflow.name == "sd-turbo-controlnet-streamdiffusion-trt-api.json"
    assert manifest.custom_nodes()[
        "https://github.com/muxionlabs/ComfyUI-StreamDiffusion"
    ].startswith("13e44c2")
    hf = {model.hf_repo for model in manifest.models if model.is_hf}
    assert {
        "stabilityai/sd-turbo",
        "thibaud/controlnet-sd21-depth-diffusers",
        "thibaud/controlnet-sd21-hed-diffusers",
        "thibaud/controlnet-sd21-color-diffusers",
    } <= hf
    assert [engine.name for engine in manifest.engines] == ["depth-anything"]
    # The engine the workflow's depth_tensorrt preprocessor loads is the one built.
    engine = manifest.engines[0].output
    assert engine.split("/", 1)[1] in manifest.workflow.read_text()


def test_revision_tracks_behaviour_not_location(tmp_path):
    root = _manifest_dir(tmp_path, MINIMAL % PAYLOAD_SHA)
    first = load_manifest(root).revision()
    assert first == load_manifest(root / "pipeline.yaml").revision()
    moved = shutil.copytree(root, tmp_path / "elsewhere")
    assert load_manifest(moved).revision() == first
    (root / "workflow.json").write_text('{"1": {"changed": true}}')
    assert load_manifest(root).revision() != first


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("version: 1", "version: 2", "version must be 1"),
        ("id: test.pipe", "id: Test Pipe", "id must be"),
        ('revision: "3333333333333333333333333333333333333333"', "revision: main", "40-char"),
        ("type: SHA256", "type: MD5", "SHA256"),
        ("https://example.com/w.bin", "http://example.com/w.bin", "https"),
        ("models/checkpoints/w.bin", "/abs/w.bin", "relative"),
        ("backend: comfy_workflow", "backend: ''", "backend is required"),
        ("env_group: group", "env_groups: group", "unknown keys"),
    ],
)
def test_invalid_manifests_are_rejected(tmp_path, old, new, message):
    body = (MINIMAL % PAYLOAD_SHA).replace(old, new)
    with pytest.raises(ManifestError, match=message):
        load_manifest(_manifest_dir(tmp_path, body))


def test_realtime_entry_inherits_manifest_and_operator_wins(tmp_path, monkeypatch):
    root = _manifest_dir(tmp_path, MINIMAL % PAYLOAD_SHA)
    env_root = tmp_path / "envs"
    (env_root / "group" / "bin").mkdir(parents=True)
    (env_root / "group" / "bin" / "python").write_text("")
    monkeypatch.setenv("COMFYSTREAM_ENV_ROOT", str(env_root))
    config = tmp_path / "realtime.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            pipelines:
              p:
                pipeline: {root.name}
                app: x/p
                port: 9201
                cold_start_s: 30
                presets: {{b: {{prompt: operator}}}}
                options: {{width: 512}}
            """
        )
    )
    (spec,), _ = load_realtime_config(config)
    assert spec.backend == "comfy_workflow" and spec.model == "org/repo"
    assert spec.cold_start_s == 30
    assert spec.presets == {"a": {"prompt": "from manifest"}, "b": {"prompt": "operator"}}
    assert spec.options["width"] == 512 and spec.options["height"] == 256
    assert spec.options["workflow"] == str((root / "workflow.json").resolve())
    assert spec.options["pipeline_revision"] == load_manifest(root).revision()
    assert spec.python == str(env_root / "group" / "bin" / "python")


def test_realtime_entry_with_a_bad_manifest_names_the_pipeline(tmp_path):
    config = tmp_path / "realtime.yaml"
    config.write_text("pipelines:\n  p: {pipeline: missing, app: x/p, port: 9202}\n")
    with pytest.raises(RealtimeSpecError, match="^p: "):
        load_realtime_config(config)


def test_repo_config_resolves_the_staged_manifest():
    specs, _ = load_realtime_config(REPO / "configs" / "realtime.yaml")
    staged = {spec.name: spec for spec in specs}["sd-turbo-controlnet"]
    assert staged.options["controlnet_params"] == {
        "depth_scale": 0,
        "soft_edge_scale": 1,
        "color_scale": 2,
    }
    assert "classic" in staged.presets
    assert staged.env["HF_HUB_OFFLINE"] == "1"


class FakeRunner:
    """Stands in for subprocess.run: git plumbing plus recorded commands."""

    def __init__(self, heads: dict[str, str], deps_changed: bool = False):
        self.heads = heads
        self.deps_changed = deps_changed
        self.commands: list[list[str]] = []
        self.git: list[list[str]] = []

    def __call__(self, command, **kwargs):
        if command[:2] == ["git", "-C"]:
            name, verb = Path(command[2]).name, command[3]
            self.git.append(list(command[3:]))
            if verb == "rev-parse":
                head = self.heads.get(name, "")
                return SimpleNamespace(returncode=0 if head else 1, stdout=head + "\n")
            if verb == "diff":
                return SimpleNamespace(returncode=1 if self.deps_changed else 0, stdout="")
            if verb == "checkout":
                self.heads[name] = command[-1]
            return SimpleNamespace(returncode=0, stdout="")
        self.commands.append(list(command))
        if "--out" in command:
            Path(command[command.index("--out") + 1]).write_text("engine")
        if "restore-snapshot" in command:
            self.heads["Node-Pack"] = "1" * 40
        return SimpleNamespace(returncode=0, stdout="")


def _ctx(tmp_path: Path, runner: FakeRunner, cc: str = "8.9"):
    workspace = tmp_path / "ComfyUI"
    (workspace / "custom_nodes" / "Node-Pack" / ".git").mkdir(parents=True)
    return provision_module.Context(
        workspace=workspace,
        hf_cache=tmp_path / "hf",
        state={},
        compute_capability=cc,
        python=sys.executable,
        runner=runner,
    )


def test_provision_plans_runs_and_is_idempotent(tmp_path, monkeypatch):
    manifest = load_manifest(_manifest_dir(tmp_path, MINIMAL % PAYLOAD_SHA))
    # The pack's requirements changed between commits, so the snapshot is restored.
    runner = FakeRunner({"Node-Pack": "0" * 40}, deps_changed=True)
    ctx = _ctx(tmp_path, runner)
    monkeypatch.setattr(provision_module.shutil, "which", lambda name: None)
    cm_cli = ctx.workspace / "custom_nodes" / "ComfyUI-Manager" / "cm-cli.py"
    cm_cli.parent.mkdir(parents=True)
    cm_cli.write_text("")

    def fake_download(url, target, sha256):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(PAYLOAD)

    def fake_snapshot_download(**kwargs):
        snap = provision_module._hf_snapshot_dir(ctx, kwargs["repo_id"], kwargs["revision"])
        snap.mkdir(parents=True)
        (snap / "config.json").write_text("{}")

    monkeypatch.setattr(provision_module, "download", fake_download)
    monkeypatch.setitem(
        sys.modules,
        "huggingface_hub",
        SimpleNamespace(snapshot_download=fake_snapshot_download),
    )

    lines: list[str] = []
    assert not provision_module.provision([manifest], ctx, dry_run=True, out=lines.append)
    assert runner.commands == []
    assert sum("[plan]" in line for line in lines) == 4  # nodes, 2 models, engine

    assert provision_module.provision([manifest], ctx, out=lines.append)
    restore = runner.commands[0]
    # Without comfy-cli, ComfyUI-Manager's cm-cli restores the snapshot.
    assert restore[:2] == [sys.executable, str(cm_cli)] and "restore-snapshot" in restore
    assert runner.commands[1][-2:] == ["--out", str(ctx.workspace / "models/tensorrt/eng.engine")]
    assert provision_module.is_provisioned(ctx.workspace, manifest)

    runner.commands.clear()
    lines.clear()
    ctx.state = provision_module._load_state(ctx.workspace)
    assert provision_module.provision([manifest], ctx, out=lines.append)
    assert runner.commands == [] and all("[ok  ]" in line for line in lines[1:])


def test_node_with_unchanged_dependencies_is_only_checked_out(tmp_path):
    manifest = load_manifest(_manifest_dir(tmp_path, MINIMAL % PAYLOAD_SHA))
    runner = FakeRunner({"Node-Pack": "0" * 40})
    ctx = _ctx(tmp_path, runner)
    (step,) = provision_module.node_steps(manifest, ctx)
    assert not step.done and "0000000 -> 1111111" in step.detail
    step.action()
    # No snapshot restore (so no pip install): fetch, compare deps, checkout.
    assert runner.commands == []
    verbs = [call[0] for call in runner.git if call[0] != "rev-parse"]
    assert verbs == ["fetch", "diff", "checkout"]
    assert runner.git[-1] == ["checkout", "--quiet", "1" * 40]
    assert provision_module.node_steps(manifest, ctx)[0].done


def test_engines_rebuild_for_another_gpu_arch(tmp_path):
    manifest = load_manifest(_manifest_dir(tmp_path, MINIMAL % PAYLOAD_SHA))
    runner = FakeRunner({"Node-Pack": "1" * 40})
    ctx = _ctx(tmp_path, runner, cc="8.6")
    provision_module.provision([manifest], ctx, only={"engines"}, out=lambda _: None)
    assert len(runner.commands) == 1
    ctx.compute_capability = "12.0"
    (step,) = provision_module.engine_steps(manifest, ctx)
    assert not step.done and "built for sm 8.6" in step.detail


def test_url_models_must_match_their_sha256(tmp_path):
    manifest = load_manifest(_manifest_dir(tmp_path, MINIMAL % ("0" * 64)))
    ctx = _ctx(tmp_path, FakeRunner({}))
    target = ctx.workspace / "models/checkpoints/w.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(PAYLOAD)
    (weights, _) = provision_module.model_steps(manifest, ctx)
    assert not weights.done


def test_download_rejects_a_hash_mismatch(tmp_path, monkeypatch):
    class Response:
        def __init__(self):
            self.chunks = [PAYLOAD, b""]

        def read(self, _size):
            return self.chunks.pop(0)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(provision_module.urllib.request, "urlopen", lambda *a, **k: Response())
    target = tmp_path / "out" / "w.bin"
    with pytest.raises(RuntimeError, match="does not match"):
        provision_module.download("https://example.com/w.bin", target, "0" * 64)
    assert not target.exists() and list(target.parent.iterdir()) == []
    provision_module.download("https://example.com/w.bin", target, PAYLOAD_SHA)
    assert target.read_bytes() == PAYLOAD


def test_load_targets_expands_realtime_configs():
    manifests = provision_module.load_targets([str(REPO / "configs" / "realtime.yaml")])
    assert [m.id for m in manifests] == ["streamdiffusion.sd-turbo-controlnet"]


GPUS = [
    fit_module.Gpu(0, "GPU-3090ti", "NVIDIA GeForce RTX 3090 Ti", 24564, (8, 6)),
    fit_module.Gpu(1, "GPU-4090", "NVIDIA GeForce RTX 4090", 24564, (8, 9)),
    fit_module.Gpu(2, "GPU-5090", "NVIDIA GeForce RTX 5090", 32607, (12, 0)),
    fit_module.Gpu(3, "GPU-t4", "Tesla T4", 15360, (7, 5)),
]


def test_fit_matches_requirements_and_packs_by_vram():
    manifest = load_manifest(SD_CN)
    result = fit_module.report([manifest], GPUS, headroom_mb=1024)
    by_uuid = {gpu["uuid"]: gpu for gpu in result["gpus"]}
    for uuid in ("GPU-3090ti", "GPU-4090", "GPU-5090"):
        assert by_uuid[uuid]["fits"] == [manifest.id]
    assert "compute capability 8.6" in by_uuid["GPU-t4"]["rejects"][manifest.id]
    assert "GPU-t4" not in result["suggested_capacity"]["gpus"]
    assert result["suggested_capacity"]["gpus"]["GPU-5090"] == 1


def test_detect_gpus_parses_nvidia_smi():
    def runner(command, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout="0, GPU-aaa, NVIDIA GeForce RTX 5090, 32607, 12.0\n"
            "1, GPU-bbb, NVIDIA RTX 4000 Ada Generation, 20475, 8.9\n",
        )

    gpus = fit_module.detect_gpus(runner)
    assert [(g.uuid, g.sm, g.vram_mb) for g in gpus] == [
        ("GPU-aaa", "sm120", 32607),
        ("GPU-bbb", "sm89", 20475),
    ]
    assert fit_module.detect_gpus(lambda *a, **k: SimpleNamespace(returncode=9, stdout="")) == []


def test_cli_dry_run_changes_nothing(tmp_path, capsys):
    code = provision_module.main([str(SD_CN), "--workspace", str(tmp_path / "ws"), "--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "streamdiffusion.sd-turbo-controlnet" in out and "[plan]" in out
    assert not (tmp_path / "ws").exists()


def test_snapshot_command_prefers_comfy_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(provision_module.shutil, "which", lambda name: "/usr/bin/comfy")
    ctx = _ctx(tmp_path, FakeRunner({}))
    command = provision_module.snapshot_command(ctx, tmp_path / "snapshot.yaml")
    assert command[:3] == ["/usr/bin/comfy", f"--workspace={ctx.workspace}", "--skip-prompt"]
    assert command[3:5] == ["node", "restore-snapshot"]


def test_compute_capability_without_a_gpu():
    def missing(*args, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    assert provision_module.compute_capability(missing) == ""
    assert subprocess  # imported for parity with the real runner
