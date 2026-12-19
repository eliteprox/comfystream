"""Supervise realtime pipelines, one single-worker ProcessPoolExecutor each.

A dedicated executor per pipeline pins the model to one long-lived process, so
its CUDA context, weights and engines are isolated from the streaming Pipeline,
the fal batch pool and every other realtime pipeline. Each spawn may use its own
interpreter (``spec.python``) so pipelines with conflicting dependencies can run
side by side. When a worker exits (idle unload, eviction, crash) the executor is
discarded and a fresh process is spawned, which is what actually returns GPU memory.

Every configured pipeline is registered. Warm pipelines that fit the capacity
policy load at boot; the rest start cold. A cold pipeline asks the supervisor
for a slot on its first stream, and the supervisor evicts loaded pipelines that
are not streaming until it fits, then waits for their processes to exit.

Registrations stay honest: workers report their state and session count, and
a pipeline that could not load right now (its slot is held by a streaming or
loading pipeline) is advertised ``busy``, which the orchestrator neither lists
nor routes. It returns to ``ready`` as soon as the blocker goes idle.

A GPU listed in ``capacity.shared_locks`` is also shared with the batch catalog
runner. The supervisor holds that lock file while any pipeline is loaded on the
GPU. Batch demand evicts the idle pipelines and releases it; a stream for a
pipeline there waits for the batch model to unload first.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
import site
import sys
import time
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import contextmanager, suppress
from multiprocessing import get_context
from multiprocessing import spawn as mp_spawn
from typing import Any, Callable, Iterator

import aiohttp
from aiohttp import web

from comfystream.gpu_admission import SharedGpuLock
from comfystream.realtime.capacity import WarmCapacity
from comfystream.realtime.spec import RealtimePipelineSpec
from comfystream.realtime.worker import (
    ACQUIRE_PATH,
    ADVERTISE_PATH,
    EVICT_PATH,
    EXIT_EVICTED,
    EXIT_IDLE,
    REPORT_PATH,
    SHUTDOWN_HEADER,
    SHUTDOWN_PATH,
    STATUS_BUSY,
    STATUS_READY,
    serve_pipeline,
)

logger = logging.getLogger(__name__)

DEFAULT_RESTART_BACKOFF_S = 10.0
SHUTDOWN_TIMEOUT_S = 30.0
# Must stay below the worker's ACQUIRE_TIMEOUT_S so the refusal reaches it.
EVICT_EXIT_TIMEOUT_S = 90.0
DEMAND_POLL_S = 0.25


def _init_worker(gpu: str) -> None:
    """Pin the GPU and restore this interpreter's site-packages.

    Spawn replaces the child's sys.path with the parent's, which drops a custom
    interpreter's own site-packages (e.g. a venv layered on the base env).
    """
    if gpu:
        os.environ["CUDA_VISIBLE_DEVICES"] = gpu
    own = [path for path in site.getsitepackages() if path not in sys.path]
    sys.path[:0] = own


@contextmanager
def _spawn_overrides(env: dict[str, str], python: str = "") -> Iterator[None]:
    """Apply ``env`` and the ``python`` interpreter to processes spawned in this block.

    ProcessPoolExecutor.submit starts its worker before returning, and the child
    reads huggingface_hub env before the pool initializer runs. The spawn
    executable is process-global in multiprocessing, so it is set only for the
    duration of the block and restored afterwards.
    """
    if python and os.name == "nt":
        # A venv launcher starts a second process and loses multiprocessing
        # handles. Follow CPython's popen_spawn_win32 strategy for a sibling venv.
        config = os.path.join(os.path.dirname(python), "..", "pyvenv.cfg")
        if os.path.isfile(config) and os.path.isfile(python):
            with open(config, encoding="utf-8") as stream:
                for line in stream:
                    key, _, value = line.partition("=")
                    if key.strip() == "home":
                        base = os.path.join(value.strip(), os.path.basename(python))
                        if os.path.isfile(base):
                            env = {**env, "__PYVENV_LAUNCHER__": python}
                            python = base
                        break
    previous_env = {key: os.environ.get(key) for key in env}
    previous_python = mp_spawn.get_executable()
    os.environ.update(env)
    if python:
        mp_spawn.set_executable(python)
    try:
        yield
    finally:
        if python:
            mp_spawn.set_executable(previous_python)
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class RealtimeSupervisor:
    def __init__(
        self,
        specs: list[RealtimePipelineSpec],
        *,
        orchestrator: str,
        orch_secret: str,
        runner_host: str = "http://127.0.0.1",
        bind_host: str = "127.0.0.1",
        usage_log: str = "",
        restart_backoff_s: float = DEFAULT_RESTART_BACKOFF_S,
        serve_fn: Callable[[dict[str, Any]], str] = serve_pipeline,
        capacity: WarmCapacity | None = None,
    ):
        self.capacity = capacity or WarmCapacity()
        self.specs = {spec.name: spec for spec in specs}
        self._external: dict[str, RealtimePipelineSpec] = {}
        boot, held = self.capacity.select([spec for spec in specs if spec.policy == "warm"])
        for name, reason in held:
            logger.info("pipeline=%s starts cold: %s", name, reason)
        # Pipelines holding a GPU slot: loaded, loading, or reserved by an acquire.
        self.loaded: set[str] = boot
        self._exited: dict[str, asyncio.Event] = {}
        self._acquire_lock = asyncio.Lock()
        # Latest worker report per pipeline: (seq, state, sessions, starting).
        self._reports: dict[str, tuple[int, str, int, bool]] = {}
        self._acquiring: set[str] = set()
        # Registration status each live worker was last told to advertise.
        self.advertised: dict[str, str] = {}
        self._reconcile_lock = asyncio.Lock()
        self._gpu_locks = {
            gpu: SharedGpuLock(path) for gpu, path in self.capacity.shared_locks.items()
        }
        # Pipelines already told to exit for batch demand, until their process is gone.
        self._yielding: set[str] = set()
        self._demand_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._broker: web.AppRunner | None = None
        self._supervisor_url = ""
        self._orchestrator = orchestrator
        self._orch_secret = orch_secret
        self._runner_host = runner_host
        self._bind_host = bind_host
        self._usage_log = usage_log
        self._restart_backoff_s = restart_backoff_s
        self._serve_fn = serve_fn
        self._shutdown_token = secrets.token_urlsafe(32)
        self._tasks: dict[str, asyncio.Task] = {}
        self._executors: dict[str, ProcessPoolExecutor] = {}
        self._closing = False

    def worker_config(
        self,
        spec: RealtimePipelineSpec,
        preload: bool = False,
        status: str = STATUS_READY,
    ) -> dict[str, Any]:
        return {
            "spec": spec.to_dict(),
            "orchestrator": self._orchestrator,
            "orch_secret": self._orch_secret,
            "runner_host": self._runner_host,
            "bind_host": self._bind_host,
            "shutdown_token": self._shutdown_token,
            "usage_log": self._usage_log,
            "gpu_max_loaded": self.capacity.gpus.get(spec.gpu, self.capacity.max_loaded),
            "exclusive": spec.name in self.capacity.exclusive,
            "supervisor_url": self._supervisor_url,
            "preload": preload,
            "status": status,
        }

    def _spawn(
        self,
        spec: RealtimePipelineSpec,
        preload: bool = False,
        status: str = STATUS_READY,
    ) -> Future:
        executor = ProcessPoolExecutor(
            max_workers=1,
            mp_context=get_context("spawn"),
            initializer=_init_worker,
            initargs=(spec.gpu,),
        )
        self._executors[spec.name] = executor
        with _spawn_overrides(spec.env, spec.python):
            return executor.submit(self._serve_fn, self.worker_config(spec, preload, status))

    def _discard(self, name: str, wait: bool = False) -> None:
        executor = self._executors.pop(name, None)
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)

    def _loaded_specs(self) -> list[RealtimePipelineSpec]:
        return [spec for spec in (*self.specs.values(), *self._external.values()) if spec.name in self.loaded]

    async def acquire_external(self, name: str, gpu: str) -> str | None:
        """Reserve the same admission slot for the parent workflow surface."""
        if name in self.specs:
            raise ValueError("External reservation collides with a managed pipeline")
        current = self._external.get(name)
        if current is not None and current.gpu != gpu:
            raise ValueError("External GPU identity changed")
        self._external[name] = RealtimePipelineSpec(
            name=name, app="workflow-surface", backend="comfy_workflow", port=0,
            gpu=gpu, policy="cold", capacity=1,
        )
        try:
            reason = await self.acquire(name)
        except BaseException:
            await asyncio.shield(self.release_external(name))
            raise
        if reason is not None:
            self._external.pop(name, None)
        else:
            self._reports[name] = (time.monotonic_ns(), "ready", 1, False)
        self._schedule_reconcile()
        return reason

    async def release_external(self, name: str) -> None:
        async with self._acquire_lock:
            self.loaded.discard(name)
            self._reports.pop(name, None)
            self._external.pop(name, None)
            self._release_idle_locks()
        self._schedule_reconcile()

    def _claim(self, gpu: str) -> bool:
        """Take a shared GPU lock without waiting, unless batch work is waiting for it."""
        lock = self._gpu_locks.get(gpu)
        if lock is None:
            return True
        return not lock.requested() and lock.try_acquire()

    def _release_idle_locks(self) -> None:
        occupied = {spec.gpu for spec in self._loaded_specs()}
        for gpu, lock in self._gpu_locks.items():
            if gpu not in occupied:
                lock.release()

    def _reserve_warm(self, spec: RealtimePipelineSpec) -> bool:
        """Whether this spawn loads at boot: a warm pipeline that still fits."""
        if spec.name in self.loaded:
            return True
        if (
            spec.policy == "warm"
            and self.capacity.refuse(self._loaded_specs(), spec) is None
            and self._claim(spec.gpu)
        ):
            self.loaded.add(spec.name)
            return True
        return False

    def _busy(self, name: str) -> bool:
        """A loaded pipeline that cannot be evicted: streaming, loading or acquiring."""
        if name in self._acquiring:
            return True
        report = self._reports.get(name)
        if report is None:
            return name in self.loaded
        _seq, state, sessions, starting = report
        return sessions > 0 or starting or state == "loading"

    def status_for(self, spec: RealtimePipelineSpec) -> str:
        """``ready`` when a stream for ``spec`` could start now, evicting idle pipelines."""
        if spec.name in self.loaded:
            return STATUS_READY
        blockers = [item for item in self._loaded_specs() if self._busy(item.name)]
        return STATUS_READY if self.capacity.refuse(blockers, spec) is None else STATUS_BUSY

    def _schedule_reconcile(self) -> None:
        if self._closing:
            return
        task = asyncio.create_task(self._reconcile())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _reconcile(self) -> None:
        """Push a status change to every registered worker whose availability moved."""
        async with self._reconcile_lock:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for spec in self.specs.values():
                    if spec.name not in self._reports:
                        continue
                    status = self.status_for(spec)
                    if self.advertised.get(spec.name) == status:
                        continue
                    applied = await self._push_status(session, spec, status)
                    if applied is not None:
                        self.advertised[spec.name] = applied

    async def _push_status(
        self, session: aiohttp.ClientSession, spec: RealtimePipelineSpec, status: str
    ) -> str | None:
        """The status the worker now advertises, or None when it could not be reached."""
        url = f"http://127.0.0.1:{spec.port}{ADVERTISE_PATH}"
        try:
            async with session.post(
                url, headers={SHUTDOWN_HEADER: self._shutdown_token}, json={"status": status}
            ) as response:
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning("advertising pipeline=%s status=%s failed: %r", spec.name, status, exc)
            return None
        if response.status != 200 or not isinstance(body, dict):
            return None
        logger.info("pipeline=%s advertises status=%s", spec.name, body.get("status"))
        return body.get("status")

    async def _handle_report(self, request: web.Request) -> web.Response:
        token = request.headers.get(SHUTDOWN_HEADER, "")
        if not hmac.compare_digest(token, self._shutdown_token):
            raise web.HTTPNotFound()
        try:
            body = await request.json()
        except ValueError:
            body = None
        name = body.get("pipeline") if isinstance(body, dict) else None
        if not isinstance(body, dict) or name not in self.specs:
            raise web.HTTPNotFound()
        try:
            report = (
                int(body["seq"]),
                str(body["state"]),
                int(body["sessions"]),
                bool(body["starting"]),
            )
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(
                text="report needs seq, state, sessions and starting"
            ) from None
        current = self._reports.get(name)
        if current is None or report[0] > current[0]:
            self._reports[name] = report
            self._schedule_reconcile()
        return web.json_response({"ok": True})

    async def acquire(self, name: str) -> str | None:
        self._acquiring.add(name)
        try:
            reason = await self._acquire(name)
            report = self._reports.get(name)
            if reason is None and (report is None or report[1] == "cold"):
                # The worker loads next; it is busy before its own report lands.
                self._reports[name] = (time.monotonic_ns(), "loading", 0, True)
            return reason
        finally:
            self._acquiring.discard(name)
            self._schedule_reconcile()

    async def _acquire(self, name: str) -> str | None:
        """Reserve a GPU slot for ``name``; returns why it cannot load, or None.

        Loaded pipelines without a session are evicted in config order until
        ``name`` fits. The requester is reserved first, so an evicted warm
        pipeline is respawned cold instead of reloading into the freed slot.
        """
        spec = self.specs[name] if name in self.specs else self._external[name]
        async with self._acquire_lock:
            if name in self.loaded:
                return None
            if self._closing:
                return "runner is shutting down"
            loop = asyncio.get_running_loop()
            deadline = loop.time() + EVICT_EXIT_TIMEOUT_S
            lock = self._gpu_locks.get(spec.gpu)
            if lock is not None and not lock.held:
                logger.info("pipeline=%s waiting for batch work to release gpu %s", name, spec.gpu)
                try:
                    await asyncio.wait_for(lock.acquire(), EVICT_EXIT_TIMEOUT_S)
                except asyncio.TimeoutError:
                    return "batch work on this gpu did not release it in time"
            remaining = self._loaded_specs()
            reason = self.capacity.refuse(remaining, spec)
            self.loaded.add(name)
            if reason is None:
                return None
            exits: list[asyncio.Event] = []
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for victim in list(remaining):
                    if reason is None:
                        break
                    if victim.name in self._external:
                        continue
                    if not await self._request_evict(session, victim):
                        continue
                    logger.info("evicting pipeline=%s for pipeline=%s", victim.name, name)
                    exits.append(self._exited[victim.name])
                    remaining.remove(victim)
                    reason = self.capacity.refuse(remaining, spec)
            if reason is not None:
                self.loaded.discard(name)
                self._release_idle_locks()
                return f"{reason}; the loaded pipelines are streaming or loading"
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(event.wait() for event in exits)),
                    max(0.0, deadline - loop.time()),
                )
            except asyncio.TimeoutError:
                self.loaded.discard(name)
                self._release_idle_locks()
                return "an evicted pipeline did not release the gpu in time"
            return None

    async def _handle_acquire(self, request: web.Request) -> web.Response:
        token = request.headers.get(SHUTDOWN_HEADER, "")
        if not hmac.compare_digest(token, self._shutdown_token):
            raise web.HTTPNotFound()
        try:
            body = await request.json()
        except ValueError:
            body = None
        name = body.get("pipeline") if isinstance(body, dict) else None
        if name not in self.specs:
            raise web.HTTPNotFound()
        reason = await self.acquire(name)
        if reason is not None:
            logger.warning("pipeline=%s cannot load: %s", name, reason)
            return web.json_response({"ok": False, "reason": reason}, status=409)
        return web.json_response({"ok": True})

    async def _start_broker(self) -> None:
        app = web.Application()
        app.router.add_post(ACQUIRE_PATH, self._handle_acquire)
        app.router.add_post(REPORT_PATH, self._handle_report)
        self._broker = web.AppRunner(app, access_log=None)
        await self._broker.setup()
        await web.TCPSite(self._broker, "127.0.0.1", 0).start()
        port = self._broker.addresses[0][1]
        self._supervisor_url = f"http://127.0.0.1:{port}"

    async def start(self) -> None:
        await self._start_broker()
        for name in [name for name in self.specs if name in self.loaded]:
            if not self._claim(self.specs[name].gpu):
                logger.info("pipeline=%s starts cold: batch work holds its gpu", name)
                self.loaded.discard(name)
        if self._gpu_locks:
            self._demand_task = asyncio.create_task(self._watch_demand(), name="realtime-demand")
        for spec in self.specs.values():
            self._tasks[spec.name] = asyncio.create_task(
                self._supervise(spec), name=f"realtime-{spec.name}"
            )

    async def _watch_demand(self) -> None:
        """Unload idle pipelines from a shared GPU that batch work is waiting for."""
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self._closing:
                await asyncio.sleep(DEMAND_POLL_S)
                for gpu, lock in self._gpu_locks.items():
                    if lock.held and lock.requested():
                        await self._yield_gpu(session, gpu)

    async def _yield_gpu(self, session: aiohttp.ClientSession, gpu: str) -> None:
        async with self._acquire_lock:
            for victim in self._loaded_specs():
                if (
                    victim.gpu != gpu
                    or victim.name in self._external
                    or victim.name in self._yielding
                    or self._busy(victim.name)
                ):
                    continue
                if await self._request_evict(session, victim):
                    logger.info("evicting pipeline=%s for batch work on gpu %s", victim.name, gpu)
                    self._yielding.add(victim.name)
            self._release_idle_locks()

    async def _supervise(self, spec: RealtimePipelineSpec) -> None:
        while not self._closing:
            preload = self._reserve_warm(spec)
            status = self.advertised[spec.name] = self.status_for(spec)
            exited = self._exited[spec.name] = asyncio.Event()
            logger.info(
                "spawning realtime pipeline=%s app=%s gpu=%s policy=%s preload=%s "
                "status=%s python=%s",
                spec.name,
                spec.app,
                spec.gpu or "default",
                spec.policy,
                preload,
                status,
                spec.python or "default",
            )
            backoff = self._restart_backoff_s
            try:
                reason = await asyncio.wrap_future(self._spawn(spec, preload, status))
                logger.info("realtime pipeline=%s exited reason=%s", spec.name, reason)
                if reason in (EXIT_IDLE, EXIT_EVICTED):
                    backoff = 0.0
            except asyncio.CancelledError:
                self._discard(spec.name)
                raise
            except Exception:
                logger.exception("realtime pipeline=%s crashed", spec.name)
            # Join the process so its CUDA context is gone before the slot is reused.
            await asyncio.to_thread(self._discard, spec.name, True)
            self.loaded.discard(spec.name)
            self._yielding.discard(spec.name)
            self._release_idle_locks()
            self._reports.pop(spec.name, None)
            self.advertised.pop(spec.name, None)
            exited.set()
            self._schedule_reconcile()
            if not self._closing and backoff:
                await asyncio.sleep(backoff)

    async def _request_shutdown(
        self, session: aiohttp.ClientSession, spec: RealtimePipelineSpec
    ) -> None:
        url = f"http://127.0.0.1:{spec.port}{SHUTDOWN_PATH}"
        with suppress(Exception):
            async with session.post(
                url, headers={SHUTDOWN_HEADER: self._shutdown_token}
            ) as response:
                await response.read()

    async def _request_evict(
        self, session: aiohttp.ClientSession, spec: RealtimePipelineSpec
    ) -> bool:
        """Ask a loaded worker to exit; it refuses while it holds a session."""
        url = f"http://127.0.0.1:{spec.port}{EVICT_PATH}"
        try:
            async with session.post(
                url, headers={SHUTDOWN_HEADER: self._shutdown_token}
            ) as response:
                await response.read()
                return response.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("evicting pipeline=%s failed: %r", spec.name, exc)
            return False

    async def close(self) -> None:
        self._closing = True
        if self._demand_task is not None:
            self._demand_task.cancel()
            await asyncio.gather(self._demand_task, return_exceptions=True)
            self._demand_task = None
        for task in list(self._background):
            task.cancel()
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            await asyncio.gather(
                *(self._request_shutdown(session, spec) for spec in self.specs.values())
            )
        tasks = list(self._tasks.values())
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_TIMEOUT_S)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for name in list(self._executors):
            self._discard(name)
        for lock in self._gpu_locks.values():
            lock.release()
        self._tasks.clear()
        if self._broker is not None:
            await self._broker.cleanup()
            self._broker = None
