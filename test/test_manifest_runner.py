"""Offering an existing server from its manifest: listed only while its readiness check passes."""

import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from comfystream.server import manifest_runner

MANIFEST = Path(__file__).resolve().parents[1] / "configs" / "voice-llm" / "runner.toml"


class FakeRegistration:
    def __init__(self, fail_updates=0):
        self.statuses = []
        self.closed = False
        self._fail_updates = fail_updates

    async def update(self, *, status):
        if self._fail_updates:
            self._fail_updates -= 1
            raise ConnectionError("orchestrator is restarting")
        self.statuses.append(status)

    async def close(self):
        self.closed = True


async def run_offer(checks, registrations):
    """Drive one readiness answer per poll, then stop. Returns how often it tried to register."""
    stop = asyncio.Event()
    answers = iter(checks)
    left = len(checks)
    attempts = 0

    async def check():
        nonlocal left
        left -= 1
        if not left:
            stop.set()
        return next(answers)

    async def register():
        nonlocal attempts
        attempts += 1
        result = registrations.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    await asyncio.wait_for(manifest_runner.offer(check, register, stop, interval_s=0), timeout=5)
    return attempts


@pytest.mark.asyncio
async def test_nothing_is_registered_before_the_server_is_ready():
    assert await run_offer([False, False], []) == 0


@pytest.mark.asyncio
async def test_registers_once_and_withdraws_on_stop():
    registration = FakeRegistration()
    assert await run_offer([False, True, True, True], [registration]) == 1
    assert registration.statuses == []
    assert registration.closed


@pytest.mark.asyncio
async def test_hides_while_not_ready_and_returns_after():
    registration = FakeRegistration()
    assert await run_offer([True, False, False, True], [registration]) == 1
    assert registration.statuses == ["busy", "ready"]


@pytest.mark.asyncio
async def test_a_refused_registration_is_retried():
    registration = FakeRegistration()
    assert await run_offer([True, True], [ConnectionError("down"), registration]) == 2
    assert registration.closed


@pytest.mark.asyncio
async def test_a_failed_status_change_is_retried():
    registration = FakeRegistration(fail_updates=1)
    await run_offer([True, False, False], [registration])
    assert registration.statuses == ["busy"]


@pytest.mark.asyncio
async def test_recovering_right_after_a_failed_hide_still_lists_it():
    # The SDK keeps a status it failed to send, so its next heartbeat would still say "busy".
    registration = FakeRegistration(fail_updates=1)
    await run_offer([True, False, True], [registration])
    assert registration.statuses == ["ready"]


@pytest.mark.asyncio
async def test_stop_interrupts_the_wait_between_checks():
    stop = asyncio.Event()
    registration = FakeRegistration()

    async def check():
        asyncio.get_running_loop().call_later(0.01, stop.set)
        return True

    async def register():
        return registration

    await asyncio.wait_for(manifest_runner.offer(check, register, stop, interval_s=60), timeout=5)
    assert registration.closed


@pytest.mark.asyncio
async def test_only_a_200_counts_as_ready():
    status = 503

    async def health(_request):
        return web.json_response({}, status=status)

    app = web.Application()
    app.router.add_get("/healthz", health)
    server = TestServer(app)
    await server.start_server()
    url = str(server.make_url("/healthz"))
    async with ClientSession() as http:
        assert not await manifest_runner.is_ready(http, url)
        status = 200
        assert await manifest_runner.is_ready(http, url)
        await server.close()
        assert not await manifest_runner.is_ready(http, url)


@pytest.mark.asyncio
async def test_voice_llm_registers_as_the_manifest_says(monkeypatch):
    pytest.importorskip("livepeer_runner_contract")
    live_runner = pytest.importorskip("livepeer_gateway.live_runner")
    seen = {}

    async def register_runner(orchestrator, **kwargs):
        seen.update(kwargs, orchestrator=orchestrator)

    monkeypatch.setattr(live_runner, "register_runner", register_runner)
    manifest = manifest_runner.load(str(MANIFEST))
    await manifest_runner.register(manifest, "https://orch.example:8936", "s3cret")

    metadata = json.loads(seen.pop("metadata"))
    assert metadata["model"]["name"] == "qwen2.5-7b-instruct"
    assert metadata["endpoints"] == {"chat_completions": {"profile": "openai.chat.v2"}}
    assert seen == {
        "orchestrator": "https://orch.example:8936",
        "secret": "s3cret",
        "runner_url": "http://127.0.0.1:8000",
        "app": "chat",
        "runner_id": "eliteprd1-qwen25-7b",
        "mode": "single-shot",
        "capacity": 4,
        "price": 0.00012,
        "currency": "usd",
        "unit": "fixed",
        "version": "",
        "auto_detect_gpu": False,
    }


def test_a_manifest_without_a_health_url_is_refused(tmp_path):
    pytest.importorskip("livepeer_runner_contract")
    text = MANIFEST.read_text()
    bare = tmp_path / "runner.toml"
    bare.write_text("\n".join(x for x in text.splitlines() if not x.startswith("health_url")))
    with pytest.raises(SystemExit, match="health_url"):
        manifest_runner.load(str(bare))
