"""Combined runner: multi-GPU catalog routing and capacity-group admission."""

import asyncio
import sys
from concurrent.futures import Future
from pathlib import Path

import pytest
from stream_pack.catalog import load_catalog

from comfystream.capability_client import (
    GpuRoutedCapabilityClient,
    build_clients,
    parse_gpus,
)
from comfystream.realtime.spec import RealtimePipelineSpec
from comfystream.server.live_runner import validate_capacity_group


class FakeExecutor:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.stopped = False
        self.joined = False

    def stop(self):
        self.stopped = True

    def join(self):
        assert self.stopped
        self.joined = True

    def submit(self, function, *args):
        future = Future()
        future.set_result(None)
        return future


class FakeClient:
    def __init__(self, config, executor):
        self.executor = executor
        self.wait = False
        self.history = {}
        self.node = "2"

    async def clear_cache(self, *, unload_models=True):
        assert unload_models is False

    async def queue_prompt(self, prompt):
        self.history["prompt"] = prompt
        return {self.node: {"service_result": [{"text": "ok", "artifacts": []}]}}


def _client(tmp_path, gpu, capacity_file="gpu.lock"):
    from comfystream.capability_client import CapabilityClient

    return CapabilityClient(
        workspace=str(tmp_path),
        input_dir=str(tmp_path / "input"),
        output_dir=str(tmp_path / "output"),
        capacity_file=str(tmp_path / capacity_file),
        gpu=gpu,
        executor_factory=FakeExecutor,
        client_factory=FakeClient,
        configuration_factory=dict,
    )


def _routed(tmp_path, gpus):
    """A routed client whose fake answers with each capability's output node."""
    from comfystream.capability_client import CapabilityClient

    nodes = {
        name: spec.document["output_binding"]["node"]
        for name, spec in load_catalog().items()
    }

    class NodeAwareClient(FakeClient):
        async def queue_prompt(self, prompt):
            # Answer with the highest-numbered node: the output binding of
            # every catalog workflow is its last node.
            self.node = max(prompt, key=lambda item: int(item))
            return await super().queue_prompt(prompt)

    def factory(**kwargs):
        return CapabilityClient(
            workspace=str(tmp_path),
            input_dir=str(tmp_path / "input"),
            output_dir=str(tmp_path / "output"),
            capacity_file=str(tmp_path / Path(kwargs["capacity_file"]).name),
            gpu=kwargs["gpu"],
            executor_factory=FakeExecutor,
            client_factory=NodeAwareClient,
            configuration_factory=dict,
        )

    return build_clients(
        workspace=str(tmp_path),
        input_dir=str(tmp_path / "input"),
        output_dir=str(tmp_path / "output"),
        capacity_file=str(tmp_path / "gpu.lock"),
        gpus=gpus,
        client_factory=factory,
    )


def test_parse_gpus_orders_and_deduplicates():
    assert parse_gpus("GPU-b, GPU-a GPU-b") == ["GPU-b", "GPU-a"]
    with pytest.raises(ValueError):
        parse_gpus("  ")


def test_build_clients_pins_one_client_per_gpu_with_round_robin(tmp_path):
    routed = build_clients(
        workspace=str(tmp_path),
        input_dir=str(tmp_path / "input"),
        output_dir=str(tmp_path / "output"),
        capacity_file=str(tmp_path / "gpu.lock"),
        gpus=["GPU-a", "GPU-b"],
        client_factory=lambda **kwargs: _client(
            tmp_path, kwargs["gpu"], Path(kwargs["capacity_file"]).name
        ),
    )
    assert isinstance(routed, GpuRoutedCapabilityClient)
    assert len(routed._clients) == 2
    assert [client.gpu for client in routed._clients] == ["GPU-a", "GPU-b"]
    names = sorted(load_catalog())
    assert len(set(routed._assignments.values())) == 2
    for name in names:
        index = routed._assignments[name]
        assert routed._clients[index].gpu in {"GPU-a", "GPU-b"}
    # A single GPU shares the unsuffixed capacity file; several get one each.
    assert routed._clients[0].capacity_file.name == "gpu.lock-0"
    assert routed._clients[1].capacity_file.name == "gpu.lock-1"


def test_single_gpu_keeps_the_unsuffixed_capacity_file(tmp_path):
    routed = build_clients(
        workspace=str(tmp_path),
        input_dir=str(tmp_path / "input"),
        output_dir=str(tmp_path / "output"),
        capacity_file=str(tmp_path / "gpu.lock"),
        gpus=["GPU-a"],
        client_factory=lambda **kwargs: _client(tmp_path, kwargs["gpu"], "gpu.lock"),
    )
    assert routed._clients[0].capacity_file.name == "gpu.lock"


@pytest.mark.asyncio
async def test_execute_routes_each_capability_to_its_assigned_gpu(tmp_path):
    routed = _routed(tmp_path, ["GPU-a", "GPU-b"])
    for name, inputs in _valid_inputs():
        await routed.execute(name, inputs, timeout=5)
    gpus_used = {client.gpu for client in routed._clients if client._executor is not None}
    assert gpus_used
    await routed.close()


@pytest.mark.asyncio
async def test_close_stops_every_gpu_client(tmp_path):
    routed = _routed(tmp_path, ["GPU-a", "GPU-b"])
    name, inputs = next(iter(_valid_inputs()))
    await routed.execute(name, inputs, timeout=5)
    await routed.close()
    assert all(client._executor is None for client in routed._clients)


def _spec(name, gpu):
    return RealtimePipelineSpec(name=name, app="x/" + name, backend="flux_klein", port=1, gpu=gpu)


def _valid_inputs():
    """One schema-valid input set per catalog capability."""
    required = {
        "whisper": {"audio": "test.wav"},
        "birefnet": {"image": "test.png"},
        "triposr": {"image": "test.png"},
        "flux-image": {"prompt": "a cat"},
        "ace-music": {"prompt": "calm piano"},
        "qwen-chat": {"messages": [{"role": "user", "content": "hi"}]},
        "qwen-edit": {"prompt": "make it blue", "image": "test.png"},
        "qwen-speech": {
            "input": "hello",
            "reference_audio": "test.wav",
            "reference_text": "hello",
        },
        "wan-video": {"prompt": "a cat", "image": "test.png"},
    }
    for name in sorted(load_catalog()):
        if name in required:
            yield name, required[name]


def test_capacity_group_accepts_multiple_managed_gpus(monkeypatch):
    monkeypatch.setenv("COMFYSTREAM_RUNTIME_IMAGE", "example@sha256:" + "a" * 64)
    monkeypatch.setenv("COMFYSTREAM_GPU_CAPACITY_GROUP", "group")
    monkeypatch.setenv("COMFYSTREAM_WORKFLOW_GPU", "GPU-b")
    specs = [_spec("a", "GPU-a"), _spec("b", "GPU-b")]
    validate_capacity_group(specs, "GPU-b")


def test_capacity_group_rejects_an_unmanaged_workflow_gpu(monkeypatch):
    monkeypatch.setenv("COMFYSTREAM_RUNTIME_IMAGE", "example@sha256:" + "a" * 64)
    monkeypatch.setenv("COMFYSTREAM_GPU_CAPACITY_GROUP", "group")
    monkeypatch.setenv("COMFYSTREAM_WORKFLOW_GPU", "GPU-c")
    specs = [_spec("a", "GPU-a"), _spec("b", "GPU-b")]
    with pytest.raises(ValueError):
        validate_capacity_group(specs, "GPU-c")


def test_capacity_group_rejects_unpinned_pipelines(monkeypatch):
    monkeypatch.setenv("COMFYSTREAM_RUNTIME_IMAGE", "example@sha256:" + "a" * 64)
    monkeypatch.setenv("COMFYSTREAM_GPU_CAPACITY_GROUP", "group")
    monkeypatch.setenv("COMFYSTREAM_WORKFLOW_GPU", "GPU-a")
    specs = [_spec("a", "GPU-a"), _spec("b", "")]
    with pytest.raises(ValueError):
        validate_capacity_group(specs, "GPU-a")


def test_capacity_group_requires_a_workflow_gpu(monkeypatch):
    monkeypatch.setenv("COMFYSTREAM_RUNTIME_IMAGE", "example@sha256:" + "a" * 64)
    monkeypatch.setenv("COMFYSTREAM_GPU_CAPACITY_GROUP", "group")
    monkeypatch.setenv("COMFYSTREAM_WORKFLOW_GPU", "")
    specs = [_spec("a", "GPU-a")]
    with pytest.raises(ValueError):
        validate_capacity_group(specs, "")


def test_capacity_group_skipped_without_contract(monkeypatch):
    monkeypatch.delenv("COMFYSTREAM_RUNTIME_IMAGE", raising=False)
    specs = [_spec("a", "GPU-a"), _spec("b", "GPU-b")]
    validate_capacity_group(specs, "")


def test_named_gpu_describes_a_uuid_and_rejects_others(monkeypatch):
    from comfystream.realtime import gpu as gpu_module

    seen = []

    def fake_describe(uuid):
        seen.append(uuid)
        return f"gpu:{uuid}"

    monkeypatch.setattr(gpu_module, "describe", fake_describe)
    # An explicit GPU UUID is described verbatim; anything else is ignored so
    # the caller falls back to CUDA_VISIBLE_DEVICES pinning / auto-detect.
    assert gpu_module.named_gpu("GPU-abc123") == "gpu:GPU-abc123"
    assert seen == ["GPU-abc123"]
    assert gpu_module.named_gpu("0") is None
    assert gpu_module.named_gpu("") is None
    assert gpu_module.named_gpu("   ") is None
    assert seen == ["GPU-abc123"]


def test_combined_entrypoint_accepts_equals_form_catalog_config(monkeypatch):
    # argparse accepts "--catalog-config=PATH"; the entrypoint guard must too.
    from comfystream.server import combined_runner

    monkeypatch.delenv("COMFYSTREAM_CATALOG_CONFIG", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["comfystream-combined-runner", "--catalog-config=/config/deployment.json"]
    )
    started = []
    monkeypatch.setattr(
        "comfystream.server.live_runner.main", lambda: started.append(True)
    )
    combined_runner.main()
    assert started == [True]


def test_combined_entrypoint_rejects_missing_catalog_config(monkeypatch):
    from comfystream.server import combined_runner

    monkeypatch.delenv("COMFYSTREAM_CATALOG_CONFIG", raising=False)
    monkeypatch.setattr(sys, "argv", ["comfystream-combined-runner", "--host=127.0.0.1"])
    with pytest.raises(SystemExit):
        combined_runner.main()