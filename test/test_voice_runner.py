"""End-to-end: a real aiortc peer drives the voice runner like a browser would."""

import asyncio
import json
import time
from fractions import Fraction

import av
import numpy as np
from aiohttp.test_utils import TestClient, TestServer
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from test_voice_agent import FakeSTT, FakeTTS, ScriptedLLM

from comfystream.server.voice_runner import Engines, RunnerSettings, build_app, parse_ice_servers
from comfystream.voice.agent import SessionConfig
from comfystream.voice.engines import LlmDelta, ToolCall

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

    asyncio.run(run())


def test_webrtc_voice_turn_with_tool_call():
    async def run():
        engines, llm = _engines()
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as client:
            session = await (await client.post("/session", json={"voice": "alloy"})).json()
            secret = session["client_secret"]["value"]

            pc = RTCPeerConnection()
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

    asyncio.run(run())
