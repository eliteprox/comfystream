import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web

from comfystream.gpu_admission import SharedGpuLock
from comfystream.realtime.capacity import WarmCapacity
from comfystream.realtime.spec import RealtimePipelineSpec
from comfystream.realtime.supervisor import RealtimeSupervisor
from comfystream.server.live_runner import _close_session


@pytest.mark.asyncio
async def test_closed_session_replaces_its_permanently_stopped_executor():
    class Pipeline:
        def __init__(self):
            self.closed = False
            self.initialized = False

        async def stop_prompts(self, cleanup=False):
            assert cleanup
            self.closed = True

        async def initialize(self):
            self.initialized = True

    app = web.Application()
    app["pipeline"] = Pipeline()
    app["pipeline_factory"] = Pipeline
    for _ in range(2):
        old = app["pipeline"]
        app["session"] = SimpleNamespace(
            text_task=None, media_in=None, video_out=None, text_out=None
        )
        await _close_session(app)
        assert old.closed
        assert app["pipeline"] is not old
        assert app["pipeline"].initialized
        assert app["session"] is None


def test_fal_advertising_is_explicit_opt_in(monkeypatch):
    import sys

    from comfystream.server.live_runner import _parse_args

    monkeypatch.setattr(sys, "argv", ["runner", "--workspace", "/tmp"])
    assert _parse_args().skip_batch is True
    monkeypatch.setattr(sys, "argv", ["runner", "--workspace", "/tmp", "--enable-fal"])
    assert _parse_args().skip_batch is False
    monkeypatch.setattr(
        sys, "argv", ["runner", "--workspace", "/tmp", "--enable-fal", "--skip-batch"]
    )
    assert _parse_args().skip_batch is True


@pytest.mark.asyncio
async def test_workflow_reservation_uses_the_same_live_gpu_slot(monkeypatch):
    import asyncio

    from comfystream.realtime.capacity import WarmCapacity
    from comfystream.realtime.spec import RealtimePipelineSpec
    from comfystream.realtime.supervisor import RealtimeSupervisor

    flux = RealtimePipelineSpec(
        name="flux", app="live/flux", backend="comfy_workflow", port=1, gpu="GPU-shared"
    )
    sd = RealtimePipelineSpec(
        name="sd", app="live/sd", backend="comfy_workflow", port=2, gpu="GPU-shared", policy="cold"
    )
    supervisor = RealtimeSupervisor(
        [flux, sd], orchestrator="", orch_secret="", capacity=WarmCapacity(max_loaded=1)
    )
    monkeypatch.setattr(supervisor, "_schedule_reconcile", lambda: None)
    supervisor.loaded = {"flux"}
    supervisor._reports["flux"] = (1, "ready", 0, False)
    supervisor._exited["flux"] = asyncio.Event()

    async def evict(_session, victim):
        assert victim.name == "flux"
        supervisor.loaded.discard(victim.name)
        supervisor._exited[victim.name].set()
        return True

    monkeypatch.setattr(supervisor, "_request_evict", evict)
    assert await supervisor.acquire_external("workflow", "GPU-shared") is None
    assert supervisor.loaded == {"workflow"}
    assert supervisor.status_for(sd) == "busy"
    assert await supervisor.acquire("sd") is not None
    assert supervisor.loaded == {"workflow"}
    await supervisor.release_external("workflow")
    assert await supervisor.acquire("sd") is None
    assert supervisor.loaded == {"sd"}


@pytest.mark.asyncio
async def test_cancelled_workflow_admission_clears_its_reservation(monkeypatch):
    import asyncio

    from comfystream.realtime.supervisor import RealtimeSupervisor

    supervisor = RealtimeSupervisor([], orchestrator="", orch_secret="")
    monkeypatch.setattr(supervisor, "_schedule_reconcile", lambda: None)
    entered = asyncio.Event()

    async def acquire(_name):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(supervisor, "acquire", acquire)
    task = asyncio.create_task(supervisor.acquire_external("workflow", "GPU-shared"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "workflow" not in supervisor._external
    assert "workflow" not in supervisor.loaded


@pytest.mark.asyncio
async def test_batch_demand_unloads_idle_live_pipelines_and_streams_wait_for_batch(
    monkeypatch, tmp_path
):
    lock_path = tmp_path / "gpu.lock"
    flux = RealtimePipelineSpec(
        name="flux", app="live/flux", backend="comfy_workflow", port=1, gpu="GPU-shared"
    )
    sd = RealtimePipelineSpec(
        name="sd", app="live/sd", backend="comfy_workflow", port=2, gpu="GPU-shared", policy="cold"
    )
    supervisor = RealtimeSupervisor(
        [flux, sd],
        orchestrator="",
        orch_secret="",
        capacity=WarmCapacity(max_loaded=1, shared_locks={"GPU-shared": str(lock_path)}),
    )
    monkeypatch.setattr(supervisor, "_schedule_reconcile", lambda: None)
    assert supervisor._claim("GPU-shared")
    supervisor.loaded = {"flux"}
    supervisor._reports["flux"] = (1, "ready", 1, False)
    supervisor._exited["flux"] = asyncio.Event()
    evicted = []

    async def evict(_session, victim):
        evicted.append(victim.name)
        supervisor.loaded.discard(victim.name)
        supervisor._release_idle_locks()
        supervisor._exited[victim.name].set()
        return True

    monkeypatch.setattr(supervisor, "_request_evict", evict)
    supervisor._demand_task = asyncio.create_task(supervisor._watch_demand())
    batch = SharedGpuLock(lock_path)
    waiting = asyncio.create_task(batch.acquire())
    try:
        # A streaming pipeline keeps the GPU; batch work waits behind it.
        await asyncio.sleep(0.6)
        assert not waiting.done() and evicted == []
        supervisor._reports["flux"] = (2, "ready", 0, False)
        await asyncio.wait_for(waiting, 3)
        assert evicted == ["flux"] and supervisor.loaded == set()
        assert not supervisor._reserve_warm(flux)

        streaming = asyncio.create_task(supervisor.acquire("sd"))
        async with asyncio.timeout(3):
            while not batch.requested():
                await asyncio.sleep(0.01)
        assert not streaming.done()
        batch.release()
        assert await asyncio.wait_for(streaming, 3) is None
        assert supervisor.loaded == {"sd"} and supervisor._gpu_locks["GPU-shared"].held
        assert not list(tmp_path.glob("gpu.lock.waiter_*"))
    finally:
        waiting.cancel()
        batch.release()
        await supervisor.close()
