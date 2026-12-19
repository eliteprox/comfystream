"""Offer an existing server on the Livepeer network, as its live runner manifest describes it.

For a server that doesn't speak Livepeer itself, such as vLLM. This process sits beside it
and carries no traffic: it registers the server once the manifest's ``health_url`` answers
200, hides it while that check fails, and withdraws it on exit.

  python -m comfystream.server.manifest_runner --manifest configs/voice-llm/runner.toml

LIVEPEER_ORCH_URL and LIVEPEER_ORCH_SECRET name the orchestrator. Needs livepeer-gateway
and livepeer-runner-contract.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from functools import partial

import aiohttp

from comfystream.sdk_compat import update_registration

log = logging.getLogger("comfystream.manifest_runner")

CHECK_INTERVAL_S = 5.0


def load(path):
    from livepeer_runner_contract.manifest import load_manifest
    from livepeer_runner_contract.standard import capabilities

    manifest = load_manifest(path, capabilities=capabilities())
    if manifest.health_url is None:
        raise SystemExit(f"{path}: [runner] health_url is required")
    return manifest


async def register(manifest, orchestrator, secret):
    from livepeer_gateway.live_runner import register_runner
    from livepeer_runner_contract.manifest import render_envelope

    return await register_runner(
        orchestrator,
        secret=secret,
        runner_url=manifest.url,
        app=manifest.app,
        runner_id=manifest.id,
        mode=manifest.mode.value,
        capacity=manifest.capacity,
        price=float(manifest.price_amount),
        currency=manifest.price_currency,
        unit=manifest.price_unit,
        metadata=render_envelope(manifest),
        version=manifest.version or "",
        auto_detect_gpu=False,
    )


async def is_ready(http, url):
    try:
        async with http.get(url) as response:
            return response.status == 200
    except (aiohttp.ClientError, TimeoutError):
        return False


async def offer(check, register, stop, *, interval_s=CHECK_INTERVAL_S):
    """Keep the listing in step with ``check`` until ``stop`` is set.

    The SDK's heartbeats already bring a registration back after an orchestrator restart.
    """
    registration = None
    accepted = None  # the status the orchestrator last took; None when a send failed
    try:
        while not stop.is_set():
            status = "ready" if await check() else "busy"
            try:
                if registration is None:
                    if status == "ready":
                        registration = await register()
                        accepted = status
                        log.info("offered on the network")
                elif status != accepted:
                    # The SDK keeps a status it failed to send, so assume nothing until this returns.
                    accepted = None
                    await update_registration(registration, status=status)
                    accepted = status
                    log.info("listed again" if status == "ready" else "hidden: not ready")
            except Exception as exc:
                log.warning("orchestrator didn't accept the change, retrying: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), interval_s)
            except TimeoutError:
                pass
    finally:
        if registration is not None:
            await registration.close()


async def run(manifest, orchestrator, secret):
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
        await offer(
            partial(is_ready, http, manifest.health_url),
            partial(register, manifest, orchestrator, secret),
            stop,
        )


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Offer an existing server from its manifest.")
    parser.add_argument("--manifest", required=True)
    args = parser.parse_args()
    asyncio.run(
        run(
            load(args.manifest),
            os.environ["LIVEPEER_ORCH_URL"],
            os.environ["LIVEPEER_ORCH_SECRET"],
        )
    )


if __name__ == "__main__":
    main()
