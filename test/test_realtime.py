import asyncio
import json
import os
import site
import socket
import subprocess
import sys
import textwrap
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import av
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from comfystream.realtime import spec as spec_module
from comfystream.realtime import worker as worker_module
from comfystream.realtime.capacity import WarmCapacity
from comfystream.realtime.params import ParamError, validate_params
from comfystream.realtime.spec import (
    RealtimePipelineSpec,
    RealtimeSpecError,
    load_realtime_config,
    load_realtime_specs,
)
from comfystream.realtime.supervisor import RealtimeSupervisor
from comfystream.realtime.worker import (
    EVICT_PATH,
    SHUTDOWN_HEADER,
    SHUTDOWN_PATH,
    PipelineWorker,
    WorkerConfig,
)

REPO = Path(__file__).resolve().parents[1]


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "realtime.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def report_env(config: dict) -> str:
    keys = ("CUDA_VISIBLE_DEVICES", "COMFYSTREAM_TEST_ENV")
    own_site = all(path in sys.path for path in site.getsitepackages())
    return "|".join(
        [os.environ.get(key, "") for key in keys]
        + [sys.executable, str(own_site), config["spec"]["name"]]
    )


class FakeBackend:
    width = 8
    height = 8

    def __init__(self, spec):
        self.batch = 1
        self.loads = 0
        self.params = {}
        self.fail = False
        self.scrubbed = False
        self.scrubbed_sessions: list[str] = []
        self.processed_sessions: list[str] = []
        self.idles = 0

    async def load(self):
        self.loads += 1

    def defaults(self):
        return {"prompt": "default prompt", "seed": -1, "input_blend": 0.5}

    def reset(self):
        self.params = {}

    async def scrub(self, session_id=""):
        self.reset()
        self.params = dict(self.defaults())
        self.scrubbed = True
        self.scrubbed_sessions.append(session_id)

    async def idle(self):
        self.idles += 1

    async def apply(self, params, session_id=""):
        self.params.update(params)

    def describe(self):
        return {"resolution": "8x8"}

    async def process(self, frames, session_id=""):
        if self.fail:
            raise RuntimeError("CUDA error: illegal memory access")
        self.processed_sessions.append(session_id)
        outs = []
        for frame in frames:
            out = av.VideoFrame.from_ndarray(np.full((8, 8, 3), 255, np.uint8), format="rgb24")
            out.pts, out.time_base = frame.pts, frame.time_base
            outs.append(out)
        return outs


class FakeOutput:
    def __init__(self, url, *, on_frame, max_segments):
        self.url = url
        self.on_frame = on_frame

    def callback_tasks(self):
        return []

    async def close(self):
        pass

    def get_stats(self):
        return {}


class FakePublish:
    instances: list["FakePublish"] = []

    def __init__(self, url, *, config):
        self.frames: list[av.VideoFrame] = []
        FakePublish.instances.append(self)

    async def write_frame(self, frame):
        self.frames.append(frame)

    async def close(self):
        pass

    def get_stats(self):
        return {}

    def white_frames(self) -> int:
        return sum(int(frame.to_ndarray(format="rgb24").min() == 255) for frame in self.frames)


class FakeRegistration:
    runner_id = "runner_test"

    def __init__(self, status: str = "ready") -> None:
        self.ended: list[str] = []
        self.status = status
        self.history: list[str] = []

    async def note_session_ended(self, session_id: str) -> None:
        self.ended.append(session_id)

    async def update(self, *, metadata=None, capacity=None, status=None) -> None:
        if status is not None:
            self.status = status
            self.history.append(status)

    async def create_trickle_channels(self, request, channels):
        return [
            {"name": "in", "url": "https://orch/in"},
            {"name": "out", "url": "https://orch/out"},
        ]

    async def close(self):
        pass


def test_repo_config_parses():
    specs, capacity = load_realtime_config(REPO / "configs" / "realtime.yaml")
    by_name = {spec.name: spec for spec in specs}
    assert by_name["flux-klein"].app == "live/flux-klein"
    assert by_name["flux-klein"].port == 8720
    assert by_name["sd-turbo"].gpu == by_name["flux-klein"].gpu
    assert capacity.max_loaded == 1 and capacity.gpus[by_name["sd-turbo"].gpu] == 1
    assert all(spec.capacity == 1 for spec in specs)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            """
            pipelines:
              a: {app: x/a, backend: flux_klein, port: 9000}
              b: {app: x/b, backend: flux_klein, port: 9000}
            """,
            "ports must be unique",
        ),
        (
            """
            pipelines:
              a: {app: x/a, backend: flux_klein, port: 9000, policy: lukewarm}
            """,
            "policy",
        ),
        (
            """
            pipelines:
              a: {app: x/a, backend: nope, port: 9000}
            """,
            "backend",
        ),
        (
            """
            pipelines:
              a: {app: x/a, backend: flux_klein, port: 9000, capacity: 2}
            """,
            "capacity",
        ),
        (
            """
            pipelines:
              a: {app: x/a, backend: flux_klein, port: 9000, gpus: 0}
            """,
            "unknown keys",
        ),
        (
            """
            capacity:
              shared_locks: {GPU-a: state/gpu.lock}
            pipelines:
              a: {app: x/a, backend: flux_klein, port: 9000}
            """,
            "absolute lock file path",
        ),
    ],
)
def test_invalid_configs(tmp_path, body, message):
    with pytest.raises(RealtimeSpecError, match=message):
        load_realtime_config(_write(tmp_path, body))


def test_spawn_pins_gpu_env_and_interpreter(tmp_path):
    path = _write(
        tmp_path,
        """
        pipelines:
          pinned:
            app: x/pinned
            backend: flux_klein
            port: 9101
            gpu: GPU-test-uuid
            env: {COMFYSTREAM_TEST_ENV: from-spec}
        """,
    )
    (spec,) = load_realtime_specs(path)
    supervisor = RealtimeSupervisor([spec], orchestrator="", orch_secret="", serve_fn=report_env)
    try:
        result = supervisor._spawn(spec).result(timeout=60)
    finally:
        supervisor._discard(spec.name)
    assert result == f"GPU-test-uuid|from-spec|{sys.executable}|True|pinned"
    assert "COMFYSTREAM_TEST_ENV" not in os.environ


def test_spawn_uses_the_pipeline_interpreter(tmp_path):
    import multiprocessing.spawn
    import venv

    env_dir = tmp_path / "env-group"
    venv.create(env_dir, system_site_packages=True, with_pip=False, symlinks=os.name != "nt")
    python = str(env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    path = _write(
        tmp_path,
        f"""
        pipelines:
          isolated:
            app: x/isolated
            backend: flux_klein
            port: 9102
            python: {python}
        """,
    )
    (spec,) = load_realtime_specs(path)
    before = multiprocessing.spawn.get_executable()
    supervisor = RealtimeSupervisor([spec], orchestrator="", orch_secret="", serve_fn=report_env)
    try:
        result = supervisor._spawn(spec).result(timeout=60)
    finally:
        supervisor._discard(spec.name)
    assert result.split("|")[2] == python
    # The process-global spawn executable is restored for the next pipeline.
    assert multiprocessing.spawn.get_executable() == before


def _worker(monkeypatch, tmp_path, policy: str, extra: str = "") -> PipelineWorker:
    monkeypatch.setitem(spec_module.BACKENDS, "flux_klein", f"{__name__}:FakeBackend")
    path = _write(
        tmp_path,
        f"""
        pipelines:
          fake:
            app: x/fake
            backend: flux_klein
            port: 9102
            policy: {policy}
            presets:
              neon: {{prompt: neon stage, input_blend: 0.4}}
            {extra}
        """,
    )
    (spec,) = load_realtime_specs(path)
    config = WorkerConfig(
        spec=spec.to_dict(),
        orchestrator="",
        orch_secret="",
        runner_host="http://127.0.0.1",
        bind_host="127.0.0.1",
        shutdown_token="secret-token",
        usage_log=str(tmp_path / "usage.jsonl"),
    )
    worker = PipelineWorker(spec, config, media_output=FakeOutput, media_publish=FakePublish)
    worker.registration = FakeRegistration()
    return worker


def _frame(pts: int) -> SimpleNamespace:
    frame = av.VideoFrame.from_ndarray(np.zeros((8, 8, 3), np.uint8), format="rgb24")
    frame.pts, frame.time_base = pts, Fraction(1, 30)
    return SimpleNamespace(kind="video", frame=frame)


async def _feed(worker: PipelineWorker, *pts: int, session_id: str = "") -> None:
    session = worker.sessions[session_id] if session_id else next(iter(worker.sessions.values()))
    for value in pts:
        await session.output.on_frame(_frame(value))
        for _ in range(5):
            await asyncio.sleep(0)


def test_cold_worker_loads_once_and_shutdown_requires_token(monkeypatch, tmp_path):
    async def scenario():
        worker = _worker(monkeypatch, tmp_path, "cold")
        async with TestClient(TestServer(worker.build_app())) as client:
            status = await (await client.get("/status")).json()
            assert status["state"] == "cold"
            assert (await client.get("/health")).status == 200

            await asyncio.gather(worker.ensure_loaded(), worker.ensure_loaded())
            assert worker.backend.loads == 1
            assert (await (await client.get("/status")).json())["state"] == "ready"

            assert (
                await client.post("/update", headers={"Livepeer-Session-Id": "s1"})
            ).status == 404
            assert (
                await client.post(SHUTDOWN_PATH, headers={SHUTDOWN_HEADER: "wrong"})
            ).status == 404
            assert not worker.stopped.done()
            response = await client.post(SHUTDOWN_PATH, headers={SHUTDOWN_HEADER: "secret-token"})
            assert response.status == 200
            assert await worker.stopped == "shutdown"

    asyncio.run(scenario())


def test_failed_load_reports_error(monkeypatch, tmp_path):
    async def scenario():
        worker = _worker(monkeypatch, tmp_path, "cold")

        async def boom():
            raise RuntimeError("out of memory")

        worker.backend.load = boom
        with pytest.raises(RuntimeError):
            await worker.ensure_loaded()
        async with TestClient(TestServer(worker.build_app())) as client:
            assert (await client.get("/health")).status == 503
            status = await (await client.get("/status")).json()
            assert status["compute"] == "unavailable"
            assert "out of memory" in status["error"]
            response = await client.post("/stream", headers={"Livepeer-Session-Id": "s1"})
            assert response.status == 503
            assert (await response.json())["error"]["code"] == "runner_unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("backend", "params", "code", "field"),
    [
        ("flux_klein", {"prompt": "  "}, "invalid_param", "prompt"),
        ("flux_klein", {"seed": True}, "invalid_param", "seed"),
        ("flux_klein", {"seed": 1.5}, "invalid_param", "seed"),
        ("flux_klein", {"input_blend": 2}, "invalid_param", "input_blend"),
        ("flux_klein", {"negative_prompt": "x"}, "unsupported_param", "negative_prompt"),
        ("comfy_workflow", {"seed": 3}, "unsupported_param", "seed"),
        ("comfy_workflow", {"workflow": {"1": {}}}, "unsupported_param", "workflow"),
    ],
)
def test_params_are_validated_deterministically(backend, params, code, field):
    with pytest.raises(ParamError) as raised:
        validate_params(backend, params)
    assert (raised.value.code, raised.value.field) == (code, field)


def test_params_are_normalized():
    assert validate_params("flux_klein", {"prompt": " neon ", "seed": 7.0, "input_blend": 1}) == {
        "prompt": "neon",
        "seed": 7,
        "input_blend": 1.0,
    }
    assert validate_params("comfy_workflow", {"negative_prompt": ""}) == {"negative_prompt": ""}


def _spec(name: str, gpu: str, policy: str = "warm") -> RealtimePipelineSpec:
    return RealtimePipelineSpec(
        name=name,
        app=f"x/{name}",
        backend="flux_klein",
        port=9000 + len(name),
        gpu=gpu,
        policy=policy,  # type: ignore[arg-type]
    )


def test_capacity_fits_two_streams_and_holds_a_third():
    gpu = "GPU-3090"
    capacity = WarmCapacity(max_loaded=4, gpus={gpu: 2})
    specs = [_spec("a", gpu), _spec("b", gpu), _spec("c", gpu)]
    chosen, held = capacity.select(specs)
    assert chosen == {"a", "b"}
    assert held[0][0] == "c"
    assert "max 2" in held[0][1]


def test_exclusive_pipeline_loads_alone():
    capacity = WarmCapacity(max_loaded=4, exclusive=frozenset({"heavy"}))
    specs = [_spec("heavy", "GPU-3090"), _spec("sd-turbo", "GPU-ada")]
    chosen, held = capacity.select(specs)
    assert chosen == {"heavy"}
    assert held[0][0] == "sd-turbo"


def test_combinations_reject_an_unlisted_pairing(tmp_path):
    path = _write(
        tmp_path,
        """
        capacity:
          max_loaded: 2
          combinations:
            - [flux-klein, sd-turbo]
            - [heavy]
        pipelines:
          flux-klein: {app: x/flux, backend: flux_klein, port: 9001}
          sd-turbo: {app: x/sd, backend: flux_klein, port: 9002}
          heavy: {app: x/heavy, backend: flux_klein, port: 9003}
        """,
    )
    specs, capacity = load_realtime_config(path)
    chosen, held = capacity.select(specs)
    assert chosen == {"flux-klein", "sd-turbo"}
    assert held[0][0] == "heavy"


def test_repo_config_advertises_capabilities():
    specs, capacity = load_realtime_config(REPO / "configs" / "realtime.yaml")
    by_name = {spec.name: spec for spec in specs}
    assert (by_name["flux-klein"].policy, by_name["sd-turbo"].policy) == ("warm", "cold")
    warm = [spec for spec in specs if spec.policy == "warm"]
    assert capacity.select(warm) == ({"flux-klein"}, [])
    assert capacity.refuse([by_name["flux-klein"]], by_name["sd-turbo"])
    for spec in specs:
        metadata = json.loads(spec.metadata())
        assert metadata["model"] and metadata["streaming"] is True
        assert metadata["inputs"] == ["video"] and metadata["outputs"] == ["video"]
        assert metadata["presets"] and "pause" in metadata["surfaces"]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("presets: {bad: {seed: nope}}", "preset 'bad'"),
        ("presets: {bad: {workflow: x}}", "not supported"),
        ("fallbacks: {default: red}", "fallback 'default'"),
    ],
)
def test_invalid_presets_and_fallbacks(tmp_path, extra, message):
    body = f"""
    pipelines:
      a: {{app: x/a, backend: flux_klein, port: 9000, {extra}}}
    """
    with pytest.raises(RealtimeSpecError, match=message):
        load_realtime_specs(_write(tmp_path, body))


def test_session_lifecycle_fallback_and_usage(monkeypatch, tmp_path):
    headers = {"Livepeer-Session-Id": "room-12-booking-9"}

    async def scenario():
        worker = _worker(monkeypatch, tmp_path, "warm")
        await worker.ensure_loaded()
        async with TestClient(TestServer(worker.build_app())) as client:
            bad = await client.post(
                "/stream", headers=headers, json={"metadata": {"room_id": "r 12"}}
            )
            assert bad.status == 400
            assert (await bad.json())["error"] == {
                "code": "invalid_metadata",
                "message": "room_id must be 1-128 characters of letters, digits or ._:@-",
                "field": "metadata.room_id",
            }
            unknown = await client.post("/stream", headers=headers, json={"preset": "nope"})
            assert (await unknown.json())["error"]["code"] == "unknown_preset"

            started = await client.post(
                "/stream",
                headers=headers,
                json={
                    "preset": "neon",
                    "seed": 42,
                    "metadata": {
                        "room_id": "r12",
                        "venue_id": "v3",
                        "booking_id": "b9",
                        "environment": "pilot",
                        "lyrics_overlay": True,
                    },
                },
            )
            assert started.status == 200
            body = await started.json()
            assert body["status"] == "active" and body["compute"] == "warm"
            assert body["estimated_startup_s"] == 0.0
            assert body["params"] == {"prompt": "neon stage", "seed": 42, "input_blend": 0.4}
            assert worker.backend.params == body["params"]
            repeat = await client.post("/stream", headers=headers, json={"prompt": "ignored"})
            assert (await repeat.json())["session"] == "room-12-booking-9"
            other = await client.post("/stream", headers={"Livepeer-Session-Id": "other"})
            assert (await other.json())["error"]["code"] == "session_conflict"

            publisher = FakePublish.instances[-1]
            await _feed(worker, 1, 2)
            assert publisher.white_frames() == 2

            paused = await (await client.post("/pause", headers=headers)).json()
            assert paused["status"] == "paused" and paused["gpu_reserved"] is True
            await _feed(worker, 3)
            assert len(publisher.frames) == 3 and publisher.white_frames() == 2
            assert (await (await client.post("/pause", headers=headers)).json())[
                "status"
            ] == "paused"
            resumed = await (await client.post("/resume", headers=headers)).json()
            assert resumed["status"] == "active" and resumed["output"] == "live"

            worker.backend.fail = True
            await _feed(worker, 4)
            session = await (await client.get("/session", headers=headers)).json()
            assert session["output"] == "fallback"
            assert session["fallback_reason"] == "generation_error"
            assert len(publisher.frames) == 4 and publisher.white_frames() == 2
            worker.backend.fail = False
            await _feed(worker, 5, 5)
            session = await (await client.get("/session", headers=headers)).json()
            assert session["output"] == "live" and publisher.white_frames() == 3

            updated = await client.post("/update", headers=headers, json={"prompt": "a nebula"})
            assert (await updated.json())["params"]["prompt"] == "a nebula"
            rejected = await client.post("/update", headers=headers, json={"metadata": {}})
            assert (await rejected.json())["error"]["code"] == "unsupported_param"

            stopped = await (await client.post("/stop", headers=headers)).json()
            assert stopped["status"] == "stopped" and stopped["already_stopped"] is False
            assert worker.backend.scrubbed is True
            assert worker.backend.params["prompt"] == "default prompt"
            assert (stopped["room_id"], stopped["venue_id"], stopped["environment"]) == (
                "r12",
                "v3",
                "pilot",
            )
            assert stopped["frames_fallback"] == 2 and stopped["errors"] == 1
            assert stopped["fallback_events"][0]["reason"] == "generation_error"
            assert stopped["cost_estimate"]["currency"] == "usd"
            again = await (await client.post("/stop", headers=headers)).json()
            assert again["already_stopped"] is True
            late = await client.post("/resume", headers=headers)
            assert (await late.json())["error"] == {
                "code": "invalid_state",
                "message": "session already stopped",
                "field": None,
                "session_status": "stopped",
            }
            restart = await client.post("/stream", headers=headers)
            assert (await restart.json())["error"]["code"] == "invalid_state"

        records = (tmp_path / "usage.jsonl").read_text().splitlines()
        assert [json.loads(line)["session"] for line in records] == ["room-12-booking-9"]

    asyncio.run(scenario())


def test_cold_start_limit_and_idle_expiry(monkeypatch, tmp_path):
    headers = {"Livepeer-Session-Id": "s1"}

    async def scenario():
        worker = _worker(monkeypatch, tmp_path, "cold", "cold_start_s: 60")
        async with TestClient(TestServer(worker.build_app())) as client:
            status = await (await client.get("/status")).json()
            assert (status["compute"], status["estimated_startup_s"]) == ("cold", 60.0)
            limited = await client.post("/stream", headers=headers, json={"max_startup_s": 35})
            assert limited.status == 503
            error = (await limited.json())["error"]
            assert error["code"] == "startup_exceeds_limit"
            assert error["estimated_startup_s"] == 60.0
            assert worker.backend.loads == 0

            started = await client.post("/stream", headers=headers, json={"idle_timeout_s": 0.5})
            body = await started.json()
            assert body["compute"] == "cold" and worker.backend.loads == 1
            assert (await (await client.get("/status")).json())["compute"] == "warm"
            await asyncio.sleep(1.6)
            session = await (await client.get("/session", headers=headers)).json()
            assert session["status"] == "expired" and session["reason"] == "no_input"
            assert not worker.sessions
            status = await (await client.get("/status")).json()
            assert status["capacity_used"] == 0
            assert worker.registration.ended == ["s1"]

    asyncio.run(scenario())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.02)


def test_cold_stream_evicts_the_idle_warm_pipeline_on_a_full_gpu(monkeypatch, tmp_path):
    monkeypatch.setitem(spec_module.BACKENDS, "flux_klein", f"{__name__}:FakeBackend")

    async def fake_register(*_args, status="ready", **_kwargs):
        return FakeRegistration(status)

    monkeypatch.setattr(worker_module, "register_runner", fake_register)
    path = _write(
        tmp_path,
        f"""
        capacity:
          max_loaded: 1
        pipelines:
          flux-klein: {{app: x/flux, backend: flux_klein, port: {_free_port()}, gpu: GPU-3090}}
          sd-turbo:
            app: x/sd
            backend: flux_klein
            port: {_free_port()}
            gpu: GPU-3090
            policy: cold
        """,
    )
    specs, capacity = load_realtime_config(path)
    ports = {spec.name: spec.port for spec in specs}
    workers: dict[str, PipelineWorker] = {}

    async def serve_in_process(config: dict) -> str:
        worker_config = WorkerConfig(**config)
        spec = RealtimePipelineSpec.from_dict(worker_config.spec)
        worker = PipelineWorker(
            spec, worker_config, media_output=FakeOutput, media_publish=FakePublish
        )
        runner = web.AppRunner(worker.build_app())
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", spec.port).start()
        try:
            await worker.start()
            workers[spec.name] = worker
            return await worker.stopped
        finally:
            await worker.close()
            await runner.cleanup()

    async def scenario():
        loop = asyncio.get_running_loop()
        supervisor = RealtimeSupervisor(
            specs, orchestrator="", orch_secret="", restart_backoff_s=0, capacity=capacity
        )
        supervisor._spawn = lambda spec, preload=False, status="ready": (
            asyncio.run_coroutine_threadsafe(
                serve_in_process(supervisor.worker_config(spec, preload, status)), loop
            )
        )

        def registered(flux: str, sd: str):
            return lambda: (
                (
                    workers["flux-klein"].registration.status,
                    workers["sd-turbo"].registration.status,
                )
                == (flux, sd)
            )

        await supervisor.start()
        await _until(lambda: len(workers) == 2)
        assert (workers["flux-klein"].state, workers["sd-turbo"].state) == ("ready", "cold")
        assert supervisor.loaded == {"flux-klein"}
        await _until(registered("ready", "ready"))
        flux = workers["flux-klein"]

        async with aiohttp.ClientSession() as client:

            async def stream(name: str, session_id: str):
                url = f"http://127.0.0.1:{ports[name]}/stream"
                async with client.post(url, headers={"Livepeer-Session-Id": session_id}) as resp:
                    return resp.status, await resp.json()

            status, body = await stream("sd-turbo", "sd-1")
            assert status == 200 and body["compute"] == "cold"
            assert workers["sd-turbo"].backend.loads == 1
            assert flux.stopped.result() == "evicted"
            await _until(lambda: workers["flux-klein"] is not flux)
            assert workers["flux-klein"].state == "cold"
            assert supervisor.loaded == {"sd-turbo"}
            # sd-turbo is streaming, so flux-klein is hidden from the orchestrator.
            await _until(registered("busy", "ready"))
            await asyncio.sleep(0.2)
            assert "ready" not in workers["flux-klein"].registration.history

            status, body = await stream("flux-klein", "flux-1")
            assert status == 503 and body["error"]["code"] == "capacity_unavailable"
            assert workers["sd-turbo"].sessions
            assert supervisor.loaded == {"sd-turbo"}

            refused = await workers["sd-turbo"].advertise("busy")
            assert refused is None and workers["sd-turbo"].registration.status == "ready"

            await workers["sd-turbo"].end_all("stopped", "test")
            await _until(registered("ready", "ready"))
            assert workers["sd-turbo"].state == "ready" and supervisor.loaded == {"sd-turbo"}

            status, body = await stream("flux-klein", "flux-2")
            assert status == 200 and workers["flux-klein"].backend.loads == 1
            assert supervisor.loaded == {"flux-klein"}
            await _until(lambda: workers["sd-turbo"].state == "cold")
            await _until(registered("ready", "busy"))

        await supervisor.close()

    asyncio.run(scenario())


def test_multi_session_pipeline_isolates_sessions_and_blocks_eviction(monkeypatch, tmp_path):
    monkeypatch.setitem(spec_module.SESSION_LIMITS, "flux_klein", 2)

    async def scenario():
        worker = _worker(monkeypatch, tmp_path, "warm", "capacity: 2")
        await worker.ensure_loaded()
        token = {SHUTDOWN_HEADER: "secret-token"}
        async with TestClient(TestServer(worker.build_app())) as client:
            for session_id in ("a", "b"):
                started = await client.post("/stream", headers={"Livepeer-Session-Id": session_id})
                assert started.status == 200
            full = await client.post("/stream", headers={"Livepeer-Session-Id": "c"})
            assert (await full.json())["error"]["code"] == "session_conflict"
            status = await (await client.get("/status")).json()
            assert (status["capacity"], status["capacity_used"]) == (2, 2)
            assert status["sessions"] == ["a", "b"]

            await _feed(worker, 1, session_id="b")
            await _feed(worker, 1, session_id="a")
            assert worker.backend.processed_sessions == ["b", "a"]

            await client.post("/stop", headers={"Livepeer-Session-Id": "a"})
            assert worker.backend.scrubbed_sessions == ["a"] and worker.backend.idles == 0
            assert list(worker.sessions) == ["b"]
            assert (await client.post(EVICT_PATH, headers=token)).status == 409

            await client.post("/stop", headers={"Livepeer-Session-Id": "b"})
            assert worker.backend.idles == 1
            assert (await client.post(EVICT_PATH, headers=token)).status == 200
            assert await worker.stopped == "evicted"

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_comfy_backend_close_joins_nested_pipeline():
    from comfystream.realtime.comfy_backend import ComfyWorkflowBackend

    class Pipeline:
        closed = False

        async def stop_prompts(self, cleanup=False):
            assert cleanup
            self.closed = True

    backend = object.__new__(ComfyWorkflowBackend)
    pipeline = backend.pipeline = Pipeline()
    await backend.close()
    assert pipeline.closed
    assert backend.pipeline is None
    await backend.close()


SD_TURBO_CN_WORKFLOW = "workflows/comfystream/sd-turbo-controlnet-streamdiffusion-trt-api.json"
SD_PARAMS = [
    "prompt",
    "negative_prompt",
    "t_index_list",
    "guidance_scale",
    "delta",
    "depth_scale",
    "soft_edge_scale",
    "color_scale",
    "prompt_transition_s",
]


@pytest.mark.parametrize(
    ("value", "expected"),
    [([0, 10, 20, 24], [0, 10, 20, 24]), ("8, 16", [8, 16]), ("[3]", [3]), ([4.0, 9], [4, 9])],
)
def test_t_index_list_is_normalized(value, expected):
    params = validate_params("comfy_workflow", {"t_index_list": value}, SD_PARAMS)
    assert params == {"t_index_list": expected}


@pytest.mark.parametrize(
    "value",
    [[], [10, 5], [5, 5], [0, 1, 2, 3, 4], [-1], [100], [1.5], "a,b", [True], 7],
)
def test_t_index_list_rejects_bad_values(value):
    with pytest.raises(ParamError) as exc:
        validate_params("comfy_workflow", {"t_index_list": value}, SD_PARAMS)
    assert exc.value.field == "t_index_list"


def test_controlnet_scales_are_bounded():
    assert validate_params("comfy_workflow", {"depth_scale": 1}, SD_PARAMS) == {"depth_scale": 1.0}
    with pytest.raises(ParamError):
        validate_params("comfy_workflow", {"depth_scale": 1.5}, SD_PARAMS)


def _sd_backend(**options):
    from comfystream.realtime.comfy_backend import ComfyWorkflowBackend

    spec = RealtimePipelineSpec(
        name="sd-turbo",
        app="x/sd-turbo",
        backend="comfy_workflow",
        port=9100,
        options={
            "workflow": SD_TURBO_CN_WORKFLOW,
            "prompt_nodes": ["59"],
            "params": SD_PARAMS,
            "controlnet_params": {"depth_scale": 0, "soft_edge_scale": 1, "color_scale": 2},
            **options,
        },
    )
    backend = ComfyWorkflowBackend(spec)
    backend._load_workflow()
    return backend


def test_sd_turbo_workflow_defaults_come_from_the_sampler_node():
    backend = _sd_backend()
    defaults = backend.defaults()
    assert defaults["t_index_list"] == [0, 10, 20, 24]
    assert (defaults["depth_scale"], defaults["soft_edge_scale"], defaults["color_scale"]) == (
        0.5,
        0.2,
        0.15,
    )
    assert defaults["delta"] == 0.6 and defaults["guidance_scale"] == 1.0
    assert backend.max_t_index == 24
    # Every ControlNet the sampler scales is declared (and loaded) on the config node.
    declared = json.loads(backend.workflow["52"]["inputs"]["controlnets_json"])
    assert [cn["model_id"].split("/")[1] for cn in declared] == [
        "controlnet-sd21-depth-diffusers",
        "controlnet-sd21-hed-diffusers",
        "controlnet-sd21-color-diffusers",
    ]
    assert [cn["conditioning_scale"] for cn in declared] == [0.5, 0.2, 0.15]


def test_live_params_render_onto_sampler_inputs_only():
    backend = _sd_backend()
    loader_before = json.dumps(backend.workflow["52"], sort_keys=True)
    backend.params.update(t_index_list=[16, 24], depth_scale=0.9, color_scale=0.0)
    rendered = backend._render_workflow()
    sampler = rendered["59"]["inputs"]
    assert sampler["t_index_list"] == "16,24"
    assert json.loads(sampler["conditioning_scales"]) == {"0": 0.9, "1": 0.2, "2": 0.0}
    assert "depth_scale" not in sampler
    # The config and loader nodes stay byte-identical, so ComfyUI keeps the
    # loaded wrapper cached and a live change never reloads the model.
    assert json.dumps(rendered["52"], sort_keys=True) == loader_before
    assert rendered["47"] == backend.workflow["47"]


def test_t_index_beyond_steps_is_refused():
    backend = _sd_backend()
    with pytest.raises(ParamError) as exc:
        asyncio.run(backend.apply({"t_index_list": [10, 30]}))
    assert exc.value.field == "t_index_list"


def test_controlnet_params_must_be_declared():
    with pytest.raises(ValueError, match="controlnet_params"):
        _sd_backend(params=["prompt"])


def test_last_fallback_holds_the_last_frame_and_falls_back_to_the_slate():
    from comfystream.realtime.fallback import FallbackFrames

    fallbacks = FallbackFrames({}, 8, 8)
    slate = fallbacks.frame("last", 1, Fraction(1, 30)).to_ndarray(format="rgb24")
    assert (slate == fallbacks.frame(None, 1, Fraction(1, 30)).to_ndarray(format="rgb24")).all()
    held = av.VideoFrame.from_ndarray(np.full((8, 8, 3), 200, dtype=np.uint8), format="rgb24")
    frame = fallbacks.frame("last", 7, Fraction(1, 30), held)
    assert frame.pts == 7
    assert (frame.to_ndarray(format="rgb24") == 200).all()
    # A held frame from before a resolution change is not reused.
    small = av.VideoFrame.from_ndarray(np.zeros((4, 4, 3), dtype=np.uint8), format="rgb24")
    assert fallbacks.frame("last", 8, Fraction(1, 30), small).width == 8


def test_default_fallback_can_be_last(tmp_path):
    path = _write(
        tmp_path,
        """
        pipelines:
          p:
            app: x/p
            backend: comfy_workflow
            port: 9001
            fallbacks: {default: last}
            options: {workflow: w.json}
        """,
    )
    specs, _ = load_realtime_config(path)
    assert specs[0].fallbacks == {"default": "last"}
    bad = _write(
        tmp_path,
        """
        pipelines:
          p:
            app: x/p
            backend: comfy_workflow
            port: 9001
            fallbacks: {last: "#000000"}
            options: {workflow: w.json}
        """,
    )
    with pytest.raises(RealtimeSpecError, match="built in"):
        load_realtime_config(bad)


def test_repo_config_stages_the_controlnet_pipeline_beside_sd_turbo():
    specs, capacity = load_realtime_config(REPO / "configs" / "realtime.yaml")
    by_name = {spec.name: spec for spec in specs}
    staged, live = by_name["sd-turbo-controlnet"], by_name["sd-turbo"]
    # The client's live pipeline keeps its workflow until the staged one is signed off.
    assert live.options["workflow"].endswith("sd-turbo-streamdiffusion-trt-api.json")
    # The staged entry takes its workflow, params and presets from its manifest.
    assert staged.options["workflow"] == str(REPO / SD_TURBO_CN_WORKFLOW)
    assert staged.options["pipeline_id"] == "streamdiffusion.sd-turbo-controlnet"
    assert staged.options["pipeline_revision"].startswith("sha256:")
    assert staged.model == "stabilityai/sd-turbo" and staged.cold_start_s == 45
    assert staged.gpu == live.gpu and staged.policy == "cold"
    assert staged.port not in {spec.port for spec in specs if spec is not staged}
    assert staged.presets["classic"]["t_index_list"] == [8, 16]
    # The packaged copy of the workflow matches the checkout.
    packaged = REPO / "src" / "comfystream" / "assets" / SD_TURBO_CN_WORKFLOW
    assert packaged.read_text() == (REPO / SD_TURBO_CN_WORKFLOW).read_text()


def test_stream_envelope_declares_its_keepalive(monkeypatch):
    from comfystream.runner_contract import realtime_envelope

    monkeypatch.setenv("COMFYSTREAM_RUNTIME_IMAGE", "comfystream@sha256:" + "a" * 64)
    spec = RealtimePipelineSpec(name="ff", app="x/ff", backend="ffmpeg_filter", port=9001, gpu="0")
    raw = realtime_envelope(spec, compute="gpu", startup_s=5)
    stream = json.loads(raw)["endpoints"]["stream"]
    assert stream["keepalive"] == "/health" and stream["stop"] == "/stop"
    assert len(raw.encode()) <= 1024
