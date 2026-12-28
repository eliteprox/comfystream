"""Pipeline manifests, realtime.yaml resolution, provisioning and hardware fit."""

from __future__ import annotations

import hashlib
import json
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
    ].startswith("a704606")
    hf = {model.hf_repo for model in manifest.models if model.is_hf}
    assert {
        "stabilityai/sd-turbo",
        "thibaud/controlnet-sd21-depth-diffusers",
        "thibaud/controlnet-sd21-hed-diffusers",
        "thibaud/controlnet-sd21-color-diffusers",
    } <= hf
    # The depth engine first: the StreamDiffusion build loads the depth preprocessor.
    assert [engine.name for engine in manifest.engines] == ["depth-anything", "streamdiffusion"]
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
        ("models/checkpoints/w.bin", "C:/abs/w.bin", "relative"),
        ("models/checkpoints/w.bin", r"..\outside.bin", "relative"),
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
    (tmp_path / "hf").mkdir(exist_ok=True)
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
    assert {m.id for m in manifests} == {
        "flux.flux-klein",
        "streamdiffusion.sd-turbo",
        "streamdiffusion.sd-turbo-controlnet",
    }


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


# --- Phase 1: param schemas, provision gate, authoring ---------------------------------


def test_pipeline_defined_params_validate_and_reach_presets(tmp_path):
    from comfystream.realtime.params import ParamError, spec_params, validate_params

    body = (
        (MINIMAL % PAYLOAD_SHA)
        .replace(
            'options: {prompt_nodes: ["1"], width: 256, height: 256}',
            "options:\n"
            '      prompt_nodes: ["1"]\n'
            "      params: [prompt, strength, steps]\n"
            "      param_schema:\n"
            "        strength: {type: float, description: How far to restyle, minimum: 0, maximum: 1}\n"
            "        steps: {type: list, description: Timesteps, minimum: 0, maximum: 9, max_items: 2}\n",
        )
        .replace("b: {prompt: also manifest}", "b: {prompt: also manifest, strength: 0.25}")
    )
    root = _manifest_dir(tmp_path, body)
    config = tmp_path / "realtime.yaml"
    config.write_text(f"pipelines:\n  p: {{pipeline: {root.name}, app: x/p, port: 9203}}\n")
    (spec,), _ = load_realtime_config(config)
    assert spec.presets["b"] == {"prompt": "also manifest", "strength": 0.25}
    names, extra = spec_params(spec.options)
    assert validate_params(spec.backend, {"steps": "3,7"}, names, extra) == {"steps": [3, 7]}
    with pytest.raises(ParamError):
        validate_params(spec.backend, {"strength": 2}, names, extra)
    bad = config.read_text().replace(
        "port: 9203}", "port: 9203, options: {param_schema: {x: {type: blob}}}}"
    )
    config.write_text(bad)
    with pytest.raises(RealtimeSpecError, match="param_schema"):
        load_realtime_config(config)


def test_gate_refuses_unprovisioned_manifest_pipelines(tmp_path):
    specs, _ = load_realtime_config(REPO / "configs" / "realtime.yaml")
    workspace = tmp_path / "ComfyUI"
    keep, refused = provision_module.gate_provisioned(specs, workspace)
    assert keep == [] and {name for name, _ in refused} == {
        "flux-klein",
        "sd-turbo",
        "sd-turbo-controlnet",
    }
    by_name = {spec.name: spec for spec in specs}
    state = {
        "pipelines": {
            "flux.flux-klein": {
                "revision": by_name["flux-klein"].options["pipeline_revision"],
                "complete": True,
            },
            "streamdiffusion.sd-turbo": {"revision": "sha256:old", "complete": True},
            "streamdiffusion.sd-turbo-controlnet": {
                "revision": by_name["sd-turbo-controlnet"].options["pipeline_revision"],
                "complete": False,
            },
        }
    }
    provision_module._save_state(workspace, state)
    keep, refused = provision_module.gate_provisioned(specs, workspace)
    assert [spec.name for spec in keep] == ["flux-klein"]
    reasons = dict(refused)
    assert "config wants" in reasons["sd-turbo"]
    assert "incomplete" in reasons["sd-turbo-controlnet"]


def test_init_drafts_snapshot_and_models_from_a_ui_workflow(tmp_path):
    from comfystream.pipelines import init as init_module

    ui = REPO / "workflows" / "comfyui" / "sd15-multi-cnet-depthanything-face.json"
    api = REPO / "workflows" / "comfystream" / "sd15-multi-cnet-depthanything-face-api.json"
    out = tmp_path / "draft"
    assert (
        init_module.main([str(ui), "--api", str(api), "--id", "sd15.face", "--out", str(out)]) == 0
    )
    snapshot = __import__("yaml").safe_load((out / "snapshot.yaml").read_text())
    assert (
        snapshot["git_custom_nodes"]["https://github.com/livepeer/ComfyUI-Stream-Pack"]["hash"]
        == "33d26c480871a69676e2dc60e6c097971f0b828e"
    )
    assert "https://github.com/ryanontheinside/ComfyUI_TensorRT" in snapshot["git_custom_nodes"]
    text = (out / "pipeline.yaml").read_text()
    # Registry packs pinned to commits need --registry; model widgets need sources.
    assert "comfyui-torch-compile@28b36d2" in text
    assert "control_v11f1p_sd15_depth_fp16.safetensors" in text
    assert (out / "workflow-api.json").read_bytes() == api.read_bytes()
    with pytest.raises(ManifestError, match="TODO"):
        load_manifest(out)
    # With the registry resolving the id, the commit becomes a git node.
    git, _, notes = init_module.node_packs(
        __import__("json").loads(ui.read_text()),
        lambda cnr_id: (
            "https://github.com/yondonfu/ComfyUI-Torch-Compile"
            if cnr_id == "comfyui-torch-compile"
            else ""
        ),
    )
    assert git["https://github.com/yondonfu/ComfyUI-Torch-Compile"]["hash"].startswith("28b36d2")
    assert not any(note.startswith("comfyui-torch-compile") for note in notes)


def test_init_reads_declared_models():
    from comfystream.pipelines import init as init_module

    ui = {
        "nodes": [
            {
                "type": "CheckpointLoaderSimple",
                "properties": {
                    "cnr_id": "comfy-core",
                    "models": [
                        {
                            "name": "sd_turbo.safetensors",
                            "url": "https://huggingface.co/stabilityai/sd-turbo/resolve/main/sd_turbo.safetensors",
                            "directory": "checkpoints",
                        }
                    ],
                },
                "widgets_values": ["sd_turbo.safetensors"],
            }
        ]
    }
    manifest, _, notes = init_module.draft(ui, {"1": {"class_type": "X", "inputs": {}}}, "a.b")
    (model,) = manifest["models"]
    assert model["paths"] == [{"path": "models/checkpoints/sd_turbo.safetensors"}]
    assert model["hashes"][0]["hash"] == "TODO"
    assert not any("sd_turbo" in note for note in notes)


# --- Phase 3: engines -----------------------------------------------------------------


def test_engine_outputs_are_keyed_by_arch_and_workflow(tmp_path):
    manifest = load_manifest(REPO / "pipelines" / "streamdiffusion" / "sdxl-turbo")
    ctx = _ctx(tmp_path, FakeRunner({}), cc="12.0")
    (step,) = provision_module.engine_steps(manifest, ctx)
    sha = manifest.workflow_sha()[:12]
    assert (
        step.detail
        == f"models/ComfyStream--engines/sm120/.built/streamdiffusion.sdxl-turbo-{sha}.json"
    )
    assert step.command[1:5] == [
        "-m",
        "comfystream.pipelines.engines",
        "streamdiffusion",
        "--workflow",
    ]
    assert step.command[5] == str(manifest.workflow)
    ctx.compute_capability = "8.9"
    assert "/sm89/" in provision_module.engine_steps(manifest, ctx)[0].detail


def test_unknown_engine_placeholders_are_rejected(tmp_path):
    body = (MINIMAL % PAYLOAD_SHA).replace('"{output}"]', '"{gpu}"]')
    with pytest.raises(ManifestError, match="placeholder"):
        load_manifest(_manifest_dir(tmp_path, body))


def test_streamdiffusion_builder_compiles_only_and_writes_marker(tmp_path):
    from comfystream.pipelines import engines

    built = {}

    class Config:
        def build_config(self, **inputs):
            built["inputs"] = inputs
            return ({"model_id": inputs["model_id"], "controlnets": [{"model_id": "cn"}]},)

    pack = SimpleNamespace(NODE_CLASS_MAPPINGS={"ControlNetTRTConfig": Config})
    calls = []
    marker = tmp_path / "engines" / "sm86" / ".built" / "x.json"
    workflow = (
        REPO / "workflows" / "comfystream" / "sd-turbo-controlnet-streamdiffusion-trt-api.json"
    )
    build = dict(
        compute_capability=(8, 6),
        load_pack=lambda workspace: pack,
        create_wrapper=lambda config, **kw: calls.append(kw),
        prepare_export=lambda: calls.append("prepared"),
        read_inputs=lambda path: engine_io[path.name],
    )
    engine_dir = tmp_path / "engines" / "sm86"
    unet = engine_dir / "stabilityai" / "sd-turbo--mode-img2img"
    unet.mkdir(parents=True)
    (unet / "unet.engine").write_bytes(b"engine")
    engine_io = {
        "unet.engine": {"sample", "timestep", "encoder_hidden_states", "input_control_middle"},
        "cnet.engine": {"sample", "controlnet_cond", "conditioning_scale"},
    }
    # StreamDiffusion only warns when a ControlNet engine fails to compile.
    with pytest.raises(RuntimeError, match="ControlNet engines were not built: cn"):
        engines.build_streamdiffusion(workflow, "52", str(tmp_path / "engines"), marker, **build)
    assert not marker.exists()
    cnet = tmp_path / "engines" / "sm86" / "controlnet_cn--min_batch-1--max_batch-4--dyn-384-1024"
    cnet.mkdir(parents=True)
    (cnet / "cnet.engine").write_bytes(b"engine")
    calls.clear()
    record = engines.build_streamdiffusion(
        workflow, "52", str(tmp_path / "engines"), marker, **build
    )
    assert calls == ["prepared", {"compile_engines_only": True}]
    assert built["inputs"]["engine_dir"] == str(tmp_path / "engines" / "sm86")
    assert built["inputs"]["style_image"] is None  # linked input
    assert record["controlnets"] == ["cn"] and marker.exists()
    with pytest.raises(ValueError, match="ControlNetTRTConfig"):
        engines.config_inputs({"59": {"class_type": "Other", "inputs": {}}}, "59")


def test_streamdiffusion_builder_rejects_engines_that_ignore_controlnets(tmp_path):
    from comfystream.pipelines import engines

    engine_dir = tmp_path / "sm89"
    unet = engine_dir / "stabilityai" / "sd-turbo--mode-img2img" / "unet.engine"
    cnet = engine_dir / "controlnet_org_cn--min_batch-1--max_batch-4--dyn-384-1024" / "cnet.engine"
    for path in (unet, cnet):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"engine")
    # What sd-turbo builds, and what StreamDiffusion's SD2.1 ControlNet export
    # produced: the UNet takes no residuals, the scale input is unnamed.
    io = {
        unet: {"sample", "timestep", "encoder_hidden_states"},
        cnet: {"sample", "timestep", "encoder_hidden_states", "controlnet_cond", "onnx::Cast_4"},
    }
    problems = engines.controlnet_engine_problems(engine_dir, ["org/cn"], io.__getitem__)
    assert problems == [
        f"{unet} has no ControlNet inputs",
        f"{cnet} has no conditioning_scale input",
    ]
    io[unet] = io[unet] | {"input_control_00", "input_control_middle"}
    io[cnet] = io[cnet] - {"onnx::Cast_4"} | {"conditioning_scale"}
    assert engines.controlnet_engine_problems(engine_dir, ["org/cn"], io.__getitem__) == []
    assert engines.controlnet_engine_problems(tmp_path / "empty", [], io.__getitem__) == [
        f"no unet.engine under {tmp_path / 'empty'}"
    ]


def test_controlnet_pipeline_has_its_own_engine_root():
    """StreamDiffusion's UNet engine path does not record ControlNet support."""
    plain = load_manifest(REPO / "pipelines" / "streamdiffusion" / "sd-turbo").realtime_entry()
    manifest = load_manifest(REPO / "pipelines" / "streamdiffusion" / "sd-turbo-controlnet")
    controlnet = manifest.realtime_entry()
    root = controlnet["options"]["engine_root"]
    assert root != plain["options"]["engine_root"]
    (build,) = [step for step in manifest.engines if step.name == "streamdiffusion"]
    relative = root.removeprefix("/workspace/ComfyUI/")
    assert build.run[list(build.run).index("--engine-root") + 1] == "{workspace}/" + relative
    assert build.output.startswith(relative + "/{sm}/")


def test_hf_models_go_to_the_pipelines_runtime_cache(tmp_path):
    manifest = load_manifest(REPO / "pipelines" / "flux" / "flux-klein")
    ctx = _ctx(tmp_path, FakeRunner({}))
    assert provision_module.hf_cache_for(manifest, ctx) == Path("/workspace/flux-klein/models/hf")
    body = (MINIMAL % PAYLOAD_SHA).replace(
        "    cold_start_s: 12\n",
        f"    cold_start_s: 12\n    env: {{HF_HUB_CACHE: {tmp_path / 'unmounted'}}}\n",
    )
    pipe = load_manifest(_manifest_dir(tmp_path, body))
    hf_step = [step for step in provision_module.model_steps(pipe, ctx) if step.name == "snap"][0]
    with pytest.raises(RuntimeError, match="mount"):
        hf_step.action()


def test_size_nodes_follow_the_pipeline_resolution():
    from comfystream.realtime.comfy_backend import ComfyWorkflowBackend
    from comfystream.realtime.spec import RealtimePipelineSpec

    manifest = load_manifest(REPO / "pipelines" / "streamdiffusion" / "sdxl-turbo")
    entry = manifest.realtime_entry()
    options = {**entry["options"], "width": 768, "height": 768}
    options.pop("engine_root")  # no GPU here to pick the sm<cc> engine directory
    spec = RealtimePipelineSpec(
        name="sdxl", app="x/sdxl", backend="comfy_workflow", port=9300, options=options
    )
    backend = ComfyWorkflowBackend(spec)
    backend._load_workflow()
    assert backend.workflow["52"]["inputs"]["width"] == 768
    assert backend.workflow["52"]["inputs"]["height"] == 768
    assert backend.defaults()["t_index_list"] == [16, 32]


# --- Phase 4: production pipelines on manifests ----------------------------------------

COMPARED = (
    "app",
    "backend",
    "port",
    "gpu",
    "policy",
    "capacity",
    "model",
    "cold_start_s",
    "session_idle_timeout_s",
    "price",
    "currency",
    "unit",
    "presets",
    "env",
)


def test_manifest_entries_resolve_like_the_inline_ones_they_replaced():
    inline, inline_capacity = load_realtime_config(
        REPO / "test" / "fixtures" / "realtime-inline-2026-12.yaml"
    )
    current, capacity = load_realtime_config(REPO / "configs" / "realtime.yaml")
    by_name = {spec.name: spec for spec in current}
    assert capacity == inline_capacity
    for old in inline:
        new = by_name[old.name]
        for field in COMPARED:
            assert getattr(new, field) == getattr(old, field), (old.name, field)
        old_options = dict(old.options)
        new_options = {
            key: value
            for key, value in new.options.items()
            if key not in ("pipeline_id", "pipeline_revision", "size_nodes", "stream_id_nodes")
        }
        assert Path(new_options.pop("workflow")).name == Path(old_options.pop("workflow")).name
        assert new_options == old_options, old.name
        assert new.metadata() == old.metadata()


def test_example_4090_5090_config_packs_by_card():
    specs, capacity = load_realtime_config(REPO / "configs" / "realtime.4090-5090.example.yaml")
    by_name = {spec.name: spec for spec in specs}
    assert by_name["sdxl-turbo-768"].options["width"] == 768
    assert by_name["sdxl-turbo-768"].options["pipeline_id"] == "streamdiffusion.sdxl-turbo"
    manifests = provision_module.load_targets(
        [str(REPO / "configs" / "realtime.4090-5090.example.yaml")]
    )
    gpus = [
        fit_module.Gpu(0, "GPU-5090", "NVIDIA GeForce RTX 5090", 32607, (12, 0)),
        fit_module.Gpu(1, "GPU-4090", "NVIDIA GeForce RTX 4090", 24564, (8, 9)),
    ]
    result = fit_module.report(manifests, gpus, headroom_mb=1024)
    by_uuid = {gpu["uuid"]: gpu for gpu in result["gpus"]}
    # Every manifest fits both cards; the 5090 holds two at once, the 4090 one.
    assert set(by_uuid["GPU-5090"]["fits"]) == {m.id for m in manifests}
    assert result["suggested_capacity"]["gpus"] == {"GPU-5090": 2, "GPU-4090": 1}


def test_repo_manifests_match_the_published_json_schema():
    import json

    import jsonschema
    import yaml

    schema = json.loads((REPO / "contracts" / "pipeline-manifest.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    manifests = sorted(
        path for path in (REPO / "pipelines").rglob("pipeline.yaml") if "drafts" not in path.parts
    )
    assert len(manifests) >= 4
    for path in manifests:
        errors = [e.message for e in validator.iter_errors(yaml.safe_load(path.read_text()))]
        assert errors == [], path
        load_manifest(path)  # and the loader agrees
    bad = yaml.safe_load((SD_CN / "pipeline.yaml").read_text())
    bad["models"][0]["hf"]["revision"] = "main"
    assert list(validator.iter_errors(bad))


def test_index_lists_every_published_manifest():
    from comfystream.pipelines import index

    catalogue = index.entries([REPO / "pipelines"], REPO)
    by_id = {entry["id"]: entry for entry in catalogue}
    assert set(by_id) == {
        "flux.flux-klein",
        "sd15.depth-face-trt",
        "streamdiffusion.sd-turbo",
        "streamdiffusion.sd-turbo-controlnet",
        "streamdiffusion.sdxl-turbo",
    }
    cn = by_id["streamdiffusion.sd-turbo-controlnet"]
    assert cn["path"] == "pipelines/streamdiffusion/sd-turbo-controlnet"
    assert cn["revision"] == load_manifest(SD_CN).revision()
    assert "thibaud/controlnet-sd21-depth-diffusers" in cn["models"]
    assert cn["requirements"]["min_compute_capability"] == "8.6"


def test_committed_index_is_current():
    import yaml

    from comfystream.pipelines import index

    committed = yaml.safe_load((REPO / "pipelines" / "index.yaml").read_text())
    assert committed["pipelines"] == index.entries([REPO / "pipelines"], REPO), (
        "regenerate: python -m comfystream.pipelines.index pipelines --source <repo@ref> "
        "> pipelines/index.yaml"
    )


def test_param_inputs_route_prompts_to_clip_text_nodes():
    from comfystream.realtime.comfy_backend import ComfyWorkflowBackend
    from comfystream.realtime.spec import RealtimePipelineSpec

    manifest = load_manifest(REPO / "pipelines" / "sd15" / "depth-face-trt")
    entry = manifest.realtime_entry()
    spec = RealtimePipelineSpec(
        name="sd15", app="x/sd15", backend="comfy_workflow", port=9400, options=entry["options"]
    )
    backend = ComfyWorkflowBackend(spec)
    backend._load_workflow()
    assert backend.defaults() == {
        "prompt": "beautiful pencil sketch, masterpiece ",
        "negative_prompt": "",
    }
    backend.params.update(prompt="neon portrait", negative_prompt="blurry")
    rendered = backend._render_workflow()
    assert rendered["5"]["inputs"]["text"] == "neon portrait"
    assert rendered["6"]["inputs"]["text"] == "blurry"
    assert "prompt" not in rendered["5"]["inputs"]
    # The image I/O nodes count as the tensor nodes ComfyStream swaps them for.
    backend.pipeline = SimpleNamespace(
        client=SimpleNamespace(
            current_prompts=[
                {
                    key: {
                        "class_type": {"LoadImage": "LoadTensor", "PreviewImage": "SaveTensor"}.get(
                            node["class_type"], node["class_type"]
                        )
                    }
                    for key, node in backend.workflow.items()
                }
            ]
        )
    )
    backend._require_workflow_active()


def test_param_inputs_must_point_at_real_inputs(tmp_path):
    from comfystream.realtime.comfy_backend import ComfyWorkflowBackend
    from comfystream.realtime.spec import RealtimePipelineSpec

    entry = load_manifest(REPO / "pipelines" / "sd15" / "depth-face-trt").realtime_entry()
    options = {**entry["options"], "param_inputs": {"prompt": "5.prompt"}}
    spec = RealtimePipelineSpec(
        name="sd15", app="x/sd15", backend="comfy_workflow", port=9401, options=options
    )
    backend = ComfyWorkflowBackend(spec)
    with pytest.raises(ValueError, match="5.prompt"):
        backend._load_workflow()


def test_controlnet_workflow_declares_conditioning_channels():
    # StreamDiffusion's config fills an unset conditioning_channels with None,
    # which its engine export cannot size, so every ControlNet states it.
    workflow = json.loads(
        (
            REPO / "workflows" / "comfystream" / "sd-turbo-controlnet-streamdiffusion-trt-api.json"
        ).read_text()
    )
    controlnets = json.loads(workflow["52"]["inputs"]["controlnets_json"])
    assert controlnets
    assert all(isinstance(cn.get("conditioning_channels"), int) for cn in controlnets)


def test_stream_id_nodes_receive_the_session_id():
    """A new session must not start on the last one's prompt ease or frames."""
    import asyncio

    from comfystream.realtime.comfy_backend import ComfyWorkflowBackend
    from comfystream.realtime.spec import RealtimePipelineSpec

    entry = load_manifest(
        REPO / "pipelines" / "streamdiffusion" / "sd-turbo-controlnet"
    ).realtime_entry()
    options = dict(entry["options"])
    options.pop("engine_root")  # no GPU here to pick the sm<cc> engine directory
    spec = RealtimePipelineSpec(
        name="cn", app="x/cn", backend="comfy_workflow", port=9500, options=options
    )
    backend = ComfyWorkflowBackend(spec)
    backend._load_workflow()
    assert backend._render_workflow()["59"]["inputs"]["stream_id"] == ""
    asyncio.run(backend.apply({"prompt": "neon"}, "session-a"))
    assert backend._render_workflow()["59"]["inputs"]["stream_id"] == "session-a"
    asyncio.run(backend.apply({}, "session-b"))
    assert backend._render_workflow()["59"]["inputs"]["stream_id"] == "session-b"

    spec.options["stream_id_nodes"] = ["404"]
    with pytest.raises(ValueError, match="stream_id node 404"):
        ComfyWorkflowBackend(spec)._load_workflow()
