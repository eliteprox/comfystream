"""End-to-end: a real aiortc peer drives the voice runner like a browser would."""

import asyncio
import json
import sys
import time
from fractions import Fraction
from types import SimpleNamespace

import av
import numpy as np
import pytest
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer
from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from test_voice_agent import FakeSTT, FakeTTS, ScriptedLLM, wire_turn

from comfystream.server.voice_runner import (
    Engines,
    RunnerSettings,
    _on_session_release,
    _stop_paid_session,
    build_app,
    parse_ice_servers,
)
from comfystream.voice.audio import decode_audio, encode_audio
from comfystream.voice.engines import LlmDelta, ToolCall
from comfystream.voice.settings import SessionConfig

RATE = 48000
FRAME = 960


class ScriptedMic(MediaStreamTrack):
    """0.3 s silence, 0.8 s tone, then silence: one VAD turn."""

    kind = "audio"

    def __init__(self):
        super().__init__()
        self._pts = 0
        self._start = None

    async def recv(self):
        if self._start is None:
            self._start = time.monotonic()
        wait = self._start + self._pts / RATE - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        seconds = self._pts / RATE
        if 0.3 <= seconds < 1.1:
            t = (self._pts + np.arange(FRAME)) / RATE
            samples = (np.sin(2 * np.pi * 220 * t) * 0.3 * 32767).astype(np.int16)
        else:
            samples = np.zeros(FRAME, dtype=np.int16)
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = RATE
        frame.pts = self._pts
        frame.time_base = Fraction(1, RATE)
        self._pts += FRAME
        return frame


def _engines():
    llm = ScriptedLLM(
        [
            [LlmDelta(tool_calls=[ToolCall(call_id="call_9", name="get_weather", arguments='{"location":"Antwerp"}')])],
            [LlmDelta(text="It is sunny in Antwerp.")],
        ]
    )
    return Engines(stt=FakeSTT(["what is the weather in antwerp"]), llm=llm, tts=FakeTTS()), llm


async def _wait_for(events, kind, count=1, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches = [e for e in events if e["type"] == kind]
        if len(matches) >= count:
            return matches[count - 1]
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {kind}; saw {[e['type'] for e in events]}")


def _run(coro):
    # aiortc UDP shutdown can stall on the Windows proactor event loop.
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return asyncio.run(coro)


def test_parse_ice_servers():
    assert parse_ice_servers("") == ()
    assert parse_ice_servers("stun:a:3478, turn:b:3478") == ({"urls": "stun:a:3478"}, {"urls": "turn:b:3478"})
    assert parse_ice_servers('[{"urls":"turn:t","username":"u","credential":"c"}]')[0]["username"] == "u"


def test_session_mint_auth_and_capacity():
    async def run():
        engines, _ = _engines()
        app = build_app(engines, RunnerSettings(capacity=1, defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            bad = await client.post("/session", json={"voice": "nope"})
            assert bad.status == 400 and (await bad.json())["error"]["param"] == "voice"

            minted = await client.post("/session", json={"voice": "echo", "model": "ignored"}, headers={"Livepeer-Session-Id": "s1"})
            body = await minted.json()
            assert minted.status == 200
            assert body["object"] == "realtime.session" and body["voice"] == "echo" and body["model"] == "fake-llm"
            assert body["client_secret"]["value"].startswith("ek_")
            assert minted.headers["Access-Control-Allow-Origin"] == "*"

            full = await client.post("/session", json={}, headers={"Livepeer-Session-Id": "s2"})
            assert full.status == 503

            sdp_headers = {"Content-Type": "application/sdp"}
            wrong_type = await client.post("/realtime", data="v=0", headers={"Content-Type": "text/plain"})
            assert wrong_type.status == 415
            no_secret = await client.post("/realtime", data="v=0", headers=sdp_headers)
            assert no_secret.status == 401
            mismatch = await client.post(
                "/realtime",
                data="v=0\r\nm=audio",
                headers={**sdp_headers, "Authorization": f"Bearer {body['client_secret']['value']}", "Livepeer-Session-Id": "other"},
            )
            assert mismatch.status == 403
            # The secret is single-use even when the attempt failed.
            reuse = await client.post("/realtime", data="v=0", headers={**sdp_headers, "Authorization": f"Bearer {body['client_secret']['value']}"})
            assert reuse.status == 401

            preflight = await client.options("/realtime")
            assert preflight.status == 204
            status = await (await client.get("/status")).json()
            assert status["protocol"] == "openai-realtime-webrtc" and status["available"] == 1

    _run(run())


def test_client_secrets_follow_openais_shape():
    async def run():
        engines, _ = _engines()
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            path, headers = "/realtime/client_secrets", {"Livepeer-Session-Id": "s1"}

            async def refused(**body):
                answer = await client.post(path, json=body, headers=headers)
                assert answer.status == 400
                return (await answer.json())["error"]["param"]

            assert await refused(session={"voice": "echo"}) == "session.voice"
            assert await refused(session={"type": "transcription"}) == "session.type"
            assert await refused(expires_after={"seconds": 5}) == "expires_after.seconds"

            session = {"type": "realtime", "audio": {"output": {"voice": "echo"}}}
            before = time.time()
            answer = await client.post(
                path,
                json={"session": session, "expires_after": {"anchor": "created_at", "seconds": 600}},
                headers=headers,
            )
            body = await answer.json()
            assert answer.status == 200 and body["value"].startswith("ek_")
            # A secret holds the call's slot, so the runner's own limit still applies.
            assert body["expires_at"] <= before + 61
            assert body["session"]["id"] == "s1" and body["session"]["type"] == "realtime"
            assert body["session"]["audio"]["output"]["voice"] == "echo"

            # An empty request works too, and voids the first secret.
            fresh = await (await client.post(path, headers=headers)).json()
            for secret, status in ((body["value"], 401), (fresh["value"], 101)):
                offered = ("realtime", f"openai-insecure-api-key.{secret}")
                if status == 401:
                    with pytest.raises(WSServerHandshakeError) as reused:
                        await client.ws_connect("/realtime", protocols=offered, headers=headers)
                    assert reused.value.status == status
                    continue
                ws = await client.ws_connect("/realtime", protocols=offered, headers=headers)
                created = await ws.receive_json(timeout=5)
                assert created["type"] == "session.created"
                assert created["session"]["output_modalities"] == ["audio"]

    _run(run())


def test_secret_in_query_when_a_proxy_drops_authorization():
    async def run():
        engines, _ = _engines()
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            secret = (await (await client.post("/session", json={})).json())["client_secret"]["value"]
            sdp = {"Content-Type": "application/sdp"}
            # Accepted (and spent): a bad offer is the SDP's fault, not the credential's.
            bad_offer = await client.post(f"/realtime?client_secret={secret}", data="v=0", headers=sdp)
            assert bad_offer.status == 400 and (await bad_offer.json())["error"]["code"] == "invalid_sdp"
            reuse = await client.post(f"/realtime?client_secret={secret}", data="v=0", headers=sdp)
            assert reuse.status == 401

    _run(run())


def test_webrtc_voice_turn_with_tool_call():
    async def run():
        engines, llm = _engines()
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            session = await (await client.post("/session", json={"voice": "alloy"})).json()
            secret = session["client_secret"]["value"]

            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            events: list[dict] = []
            received_audio = []
            pc.addTrack(ScriptedMic())
            channel = pc.createDataChannel("oai-events")

            @channel.on("message")
            def _on_message(message):
                events.append(json.loads(message))

            @channel.on("open")
            def _on_open():
                channel.send(json.dumps({
                    "type": "session.update",
                    "session": {"tools": [{"type": "function", "name": "get_weather", "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}}], "tool_choice": "auto"},
                }))

            @pc.on("track")
            def _on_track(track):
                async def _drain():
                    while True:
                        frame = await track.recv()
                        received_audio.append(np.abs(frame.to_ndarray()).max())

                asyncio.ensure_future(_drain())

            await pc.setLocalDescription(await pc.createOffer())
            offer = pc.localDescription.sdp.encode()

            async def chunked_offer():
                # Proxies stream bodies; the runner must not read only the first chunk.
                for start in range(0, len(offer), 200):
                    yield offer[start : start + 200]
                    await asyncio.sleep(0.01)

            answer = await client.post(
                "/realtime",
                data=chunked_offer(),
                headers={"Content-Type": "application/sdp", "Authorization": f"Bearer {secret}"},
            )
            assert answer.status == 201, await answer.text()
            assert answer.content_type == "application/sdp"
            await pc.setRemoteDescription(RTCSessionDescription(sdp=await answer.text(), type="answer"))

            await _wait_for(events, "session.created")
            await _wait_for(events, "session.updated")
            transcript = await _wait_for(events, "conversation.item.input_audio_transcription.completed")
            assert transcript["transcript"] == "what is the weather in antwerp"

            first = (await _wait_for(events, "response.done"))["response"]
            call = first["output"][0]
            assert call["type"] == "function_call" and call["name"] == "get_weather"

            channel.send(json.dumps({"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": call["call_id"], "output": json.dumps({"sky": "sunny"})}}))
            channel.send(json.dumps({"type": "response.create"}))
            second = (await _wait_for(events, "response.done", count=2))["response"]
            assert second["status"] == "completed"
            assert second["output"][0]["content"][0]["transcript"] == "It is sunny in Antwerp."
            await _wait_for(events, "output_audio_buffer.stopped")
            assert max(received_audio) > 500, "agent speech never reached the client track"
            assert llm.requests[1]["messages"][-1]["role"] == "tool"

            status = await (await client.get("/status")).json()
            assert status["sessions"][0]["tool_calls"] == 1 and status["available"] == 0
            hangup = await client.delete(f"/realtime/{session['id']}")
            assert hangup.status == 200
            await pc.close()
            status = await (await client.get("/status")).json()
            assert status["sessions"] == [] and status["available"] == 1

    _run(run())


async def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


def test_websocket_upgrade_auth():
    async def run():
        engines, _ = _engines()
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            plain = await client.get("/realtime")
            assert plain.status == 426 and (await plain.json())["error"]["code"] == "upgrade_required"

            with pytest.raises(WSServerHandshakeError) as unknown:
                await client.ws_connect("/realtime", headers={"Authorization": "Bearer ek_nope"})
            assert unknown.value.status == 401

            minted = await (await client.post("/session", json={}, headers={"Livepeer-Session-Id": "s1"})).json()
            with pytest.raises(WSServerHandshakeError) as mismatch:
                await client.ws_connect(
                    "/realtime",
                    headers={"Authorization": f"Bearer {minted['client_secret']['value']}", "Livepeer-Session-Id": "other"},
                )
            assert mismatch.value.status == 403

            # Browser style: the secret rides in a subprotocol, as OpenAI's JS clients send it.
            minted = await (await client.post("/session", json={}, headers={"Livepeer-Session-Id": "s1"})).json()
            secret = minted["client_secret"]["value"]
            ws = await client.ws_connect("/realtime", protocols=("realtime", f"openai-insecure-api-key.{secret}"))
            assert ws.protocol == "realtime"
            created = await ws.receive_json(timeout=5)
            assert created["type"] == "session.created" and created["session"]["id"] == "s1"
            await ws.send_str("not json")
            assert (await ws.receive_json(timeout=5))["error"]["code"] == "invalid_json"

            with pytest.raises(WSServerHandshakeError) as reused:
                await client.ws_connect("/realtime", headers={"Authorization": f"Bearer {secret}"})
            assert reused.value.status == 401

            # The caller closing the socket ends the call and frees the slot.
            await ws.close()

            async def _free():
                status = await (await client.get("/status")).json()
                return status["sessions"] == [] and status["available"] == 1

            await _wait_until(_free)

    _run(run())


def test_websocket_voice_turn_with_tool_call():
    async def run():
        engines, llm = _engines()
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            headers = {"Livepeer-Session-Id": "ws-1"}
            session = await (await client.post("/session", json={"voice": "alloy"}, headers=headers)).json()
            secret = session["client_secret"]["value"]
            ws = await client.ws_connect(
                "/realtime?model=ignored", headers={**headers, "Authorization": f"Bearer {secret}"}
            )
            events: list[dict] = []

            async def _read():
                async for message in ws:
                    events.append(json.loads(message.data))

            reader = asyncio.ensure_future(_read())
            await ws.send_json({
                "type": "session.update",
                "session": {"tools": [{"type": "function", "name": "get_weather", "parameters": {"type": "object", "properties": {"location": {"type": "string"}}}}], "tool_choice": "auto"},
            })
            audio = wire_turn()
            for start in range(0, audio.size, 480):
                await ws.send_json({"type": "input_audio_buffer.append", "audio": encode_audio(audio[start : start + 480])})

            await _wait_for(events, "session.updated")
            transcript = await _wait_for(events, "conversation.item.input_audio_transcription.completed")
            assert transcript["transcript"] == "what is the weather in antwerp"
            first = (await _wait_for(events, "response.done"))["response"]
            call = first["output"][0]
            assert call["type"] == "function_call" and call["name"] == "get_weather"

            await ws.send_json({"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": call["call_id"], "output": json.dumps({"sky": "sunny"})}})
            await ws.send_json({"type": "response.create"})
            second = (await _wait_for(events, "response.done", count=2))["response"]
            assert second["status"] == "completed"
            assert second["output"][0]["content"][0]["transcript"] == "It is sunny in Antwerp."
            deltas = [e for e in events if e["type"] == "response.audio.delta"]
            assert deltas and {d["item_id"] for d in deltas} == {second["output"][0]["id"]}
            assert max(np.abs(decode_audio(d["delta"])).max() for d in deltas) > 500
            assert not any(e["type"].startswith("output_audio_buffer.") for e in events)
            assert llm.requests[1]["messages"][-1]["role"] == "tool"

            status = await (await client.get("/status")).json()
            assert status["transports"] == ["webrtc", "websocket"]
            assert status["sessions"][0]["transport"] == "websocket"
            assert status["sessions"][0]["tool_calls"] == 1 and status["available"] == 0

            # A hangup (or the orchestrator's release) closes the socket from the runner side.
            hangup = await client.delete("/realtime/ws-1", headers=headers)
            assert hangup.status == 200
            await asyncio.wait_for(reader, timeout=5)
            assert ws.closed and ws.close_code == 1000
            status = await (await client.get("/status")).json()
            assert status["sessions"] == [] and status["available"] == 1

    _run(run())


ORCH = "https://orch.test:8936"


def _paid_app(stops, **settings):
    async def _stop(control_url, token):
        stops.append((control_url, token))

    engines, _ = _engines()
    runner = RunnerSettings(defaults=SessionConfig(model="fake-llm"), control_origins=(ORCH,), **settings)
    return build_app(engines, runner, stop_session=_stop)


def _proxied(session_id, control_origin=ORCH):
    """The headers the orchestrator's session proxy adds toward the runner."""
    return {
        "Livepeer-Session-Id": session_id,
        "Livepeer-Session-Control": f"{control_origin}/runner/live/session/{session_id}",
        "Livepeer-Session-Token": "tok",
    }


async def _webrtc_call(client, headers):
    """Mint a session and connect a WebRTC peer; returns (pc, data-channel events, session)."""
    session = await (await client.post("/session", json={"voice": "alloy"}, headers=headers)).json()
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    events: list[dict] = []
    pc.addTrack(ScriptedMic())
    channel = pc.createDataChannel("oai-events")
    channel.on("message", lambda message: events.append(json.loads(message)))
    await pc.setLocalDescription(await pc.createOffer())
    answer = await client.post(
        "/realtime",
        data=pc.localDescription.sdp,
        headers={**headers, "Content-Type": "application/sdp", "Authorization": f"Bearer {session['client_secret']['value']}"},
    )
    assert answer.status == 201, await answer.text()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=await answer.text(), type="answer"))
    # The SDP exchange starts ICE asynchronously. These tests exercise an
    # established call, so wait for it before racing hangup against setup.
    async def connected():
        return pc.connectionState == "connected"

    await _wait_until(connected)
    return pc, events, session


async def _sessions(client):
    return (await (await client.get("/status")).json())["sessions"]


def test_webrtc_call_lives_until_hangup_or_release():
    async def run():
        stops: list[tuple[str, str]] = []
        app = _paid_app(stops)
        async with TestClient(TestServer(app)) as client:
            # No sideband: the reservation holder keeps the session alive with
            # requests through the proxy, and the call has no attach deadline.
            headers = _proxied("rtc-1")
            pc, _, session = await _webrtc_call(client, headers)
            assert "sideband" not in session
            with pytest.raises(WSServerHandshakeError) as refused:
                await client.ws_connect("/realtime?call_id=rtc-1", headers=headers)
            assert refused.value.status == 401
            await asyncio.sleep(1.0)
            assert (await client.get("/healthz", headers=headers)).status == 200
            assert [s["session"] for s in await _sessions(client)] == ["rtc-1"]

            # A hangup ends the call and stops the paid session once.
            assert (await client.delete("/realtime/rtc-1", headers=headers)).status == 200
            assert await _sessions(client) == []
            assert stops == [(headers["Livepeer-Session-Control"], "tok")]
            await pc.close()

            # When the keepalives stop, the orchestrator releases the session and
            # the runner hangs up, with no stop sent back to it.
            headers = _proxied("rtc-2")
            pc, _, _ = await _webrtc_call(client, headers)
            await _on_session_release(app, SimpleNamespace(session_id="rtc-2"))
            assert await _sessions(client) == [] and len(stops) == 1
            await pc.close()

            # The peer going away ends the call and stops the paid session.
            headers = _proxied("rtc-3")
            pc, _, _ = await _webrtc_call(client, headers)

            async def _connected():
                return pc.connectionState == "connected"

            await _wait_until(_connected)
            await pc.close()

            async def _stopped():
                return await _sessions(client) == [] and len(stops) == 2

            await _wait_until(_stopped)
            assert stops[-1] == (headers["Livepeer-Session-Control"], "tok")

    _run(run())


def test_untrusted_control_origin_is_never_called():
    async def run():
        stops: list[tuple[str, str]] = []
        async with TestClient(TestServer(_paid_app(stops))) as client:
            headers = _proxied("rtc-4", control_origin="https://elsewhere.test")
            pc, _, _ = await _webrtc_call(client, headers)
            assert (await client.delete("/realtime/rtc-4", headers=headers)).status == 200
            assert stops == []
            await pc.close()

    _run(run())


def test_paid_session_stop_reaches_the_runner_stop_route():
    """The real stop (through the SDK) posts to {control}/stop with the session token."""
    pytest.importorskip("livepeer_gateway")

    async def run():
        seen: list[tuple[str, str, str]] = []

        async def _stop(request):
            seen.append((request.method, request.path, request.headers.get("Livepeer-Session-Token", "")))
            return web.json_response({"ok": True})

        orchestrator = web.Application()
        orchestrator.router.add_post("/runner/{app_id}/session/{session_id}/stop", _stop)
        async with TestServer(orchestrator) as server:
            control = str(server.make_url("/runner/app-1/session/s-1"))
            await _stop_paid_session(control, "tok")
            assert seen == [("POST", "/runner/app-1/session/s-1/stop", "tok")]
            with pytest.raises(Exception):  # an unknown session is an error the caller logs
                await _stop_paid_session(str(server.make_url("/runner/app-1/nope")), "tok")

    _run(run())


def test_control_origin_follows_the_registration():
    async def run():
        stops: list[tuple[str, str]] = []
        app = _paid_app(stops)
        async with TestClient(TestServer(app)) as client:
            # The SDK keeps the callback URL the orchestrator reported; its origin is trusted too.
            app["registration"] = SimpleNamespace(orchestrator_url="http://orch-internal:8935")
            headers = _proxied("rtc-6", control_origin="http://orch-internal:8935")
            pc, _, _ = await _webrtc_call(client, headers)
            assert (await client.delete("/realtime/rtc-6", headers=headers)).status == 200
            assert stops == [(headers["Livepeer-Session-Control"], "tok")]
            await pc.close()

    _run(run())
