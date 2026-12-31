#!/usr/bin/env python3
"""ComfyStream voice-agent live-runner: OpenAI Realtime over WebRTC or WebSocket.

Registers as a persistent Livepeer app (default ``live/voice-agent``). A
client that speaks the OpenAI Realtime WebRTC or WebSocket protocol works
unchanged once it points at the reserved session URL instead of api.openai.com:

  POST /realtime/client_secrets
                   mint an ephemeral client secret (body: {"session": settings})
                   -> {"value", "expires_at", "session": {...}, "ice_servers": [...]}
  POST /realtime   WebRTC. Content-Type: application/sdp,
                   Authorization: Bearer <secret> (or ?client_secret=<secret> behind a
                   proxy that drops Authorization); offer SDP in, answer SDP out (201)
  GET  /realtime   WebSocket upgrade. Authorization: Bearer <secret> (servers), or
                   the subprotocol "openai-insecure-api-key.<secret>" (browsers)
  POST /session    the same for clients of OpenAI's retired beta: flat settings in,
                   {"id", ..., "client_secret": {"value", "expires_at"}, "ice_servers"}
                   out, and a call that speaks the beta's event names (voice.beta)
  DELETE /realtime/{session}   hang up either kind of call
  GET  /status     engines, capacity, active sessions
  GET  /healthz
  GET  /openapi.json   the OpenAPI document for these routes and the events

WebRTC: one audio track each way (mic in, agent speech out at 48 kHz), and the
client-created ``oai-events`` data channel carries the JSON events. Media flows
directly between the client and this host, so the host must be reachable over
UDP (public address, or TURN in --ice-servers).

WebSocket: the JSON events and the audio share one connection. Audio is base64, PCM16
at 24 kHz unless the session says G.711: ``input_audio_buffer.append`` in,
``response.output_audio.delta`` out.
The whole call rides the orchestrator's HTTP proxy, so it needs no UDP. Meant
for server callers; the caller plays the audio and truncates on barge-in.

Keeping the paid session alive: livepeer/node (v1.0.9 and later) releases a
persistent session 30 s after the last request through its session proxy ends.
A WebSocket call is one open request, so it holds the session by itself. A
WebRTC call sends nothing through the proxy after the SDP answer, so whoever
reserved the session sends a request through it (GET /healthz) more often than
every 30 s. When the keepalives stop, the orchestrator releases the session
and the runner hangs up.

When a call ends, the runner stops its paid session at the orchestrator
(--no-stop-session-on-hangup keeps it), so payment ends with the call.

Either way, the client secret is single-use, expires after --secret-ttl, and is
bound to the minting request's Livepeer-Session-Id.

Livepeer integration (grep ``# Livepeer:``):
  1. register_runner()
  2. on_session_release -> close the session's peer connection
  3. registration.close()
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import numpy as np
from aiohttp import WSCloseCode, WSMsgType, web
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

from comfystream.openapi.canonical import document_bytes
from comfystream.openapi.common import openapi_link
from comfystream.openapi.voice import voice_document
from comfystream.voice import beta
from comfystream.voice.agent import RealtimeAgentSession, TurnPolicy
from comfystream.voice.audio import InboundResampler
from comfystream.voice.engines import (
    ChatModel,
    FasterWhisperSTT,
    KokoroTTS,
    OpenAICompatibleChat,
    SpeechToText,
    TextToSpeech,
)
from comfystream.voice.protocol import (
    EVENTS_CHANNEL,
    MAX_SDP_BYTES,
    MAX_WS_MESSAGE_BYTES,
    SECRET_QUERY,
    SECRET_TTL_RANGE,
    TRANSPORTS,
    WS_PROTOCOL,
    WS_SECRET_PROTOCOL,
)
from comfystream.voice.settings import (
    DEFAULT_INSTRUCTIONS,
    EventError,
    SessionConfig,
    apply_session_update,
)

log = logging.getLogger("comfystream-voice-runner")

DEFAULT_APP_ID = "live/voice-agent"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8996
# Livepeer payment tickets exceed aiohttp's default 8190-byte header limit.
HEADER_LIMIT_BYTES = 262144
PENDING_SWEEP_S = 5.0
WARMUP_TEXT = "Ready."
# Pings keep idle proxies from cutting a quiet call and detect a dead caller.
WS_HEARTBEAT_S = 20.0


@dataclass(frozen=True, slots=True)
class RunnerSettings:
    app_id: str = DEFAULT_APP_ID
    capacity: int = 1
    secret_ttl_s: float = 60.0
    ice_servers: tuple[dict[str, Any], ...] = ()
    cors_origin: str = "*"
    defaults: SessionConfig = field(default_factory=SessionConfig)
    stop_session_on_hangup: bool = True
    # Origins the runner will POST a session stop to (the orchestrator's).
    control_origins: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Dialect:
    """How one call's client and the conversation understand each other."""

    policy: TurnPolicy = TurnPolicy()
    read: Callable[[Any], Any] = lambda event: event
    # None for an event this client has no name for.
    write: Callable[[dict[str, Any]], dict[str, Any] | None] = lambda event: event


CURRENT = Dialect()
BETA = Dialect(beta.POLICY, beta.read_event, beta.write_event)


@dataclass(slots=True)
class PendingSession:
    session_id: str
    config: SessionConfig
    secret: str
    expires_at: float
    dialect: Dialect
    control_url: str = ""
    token: str = ""


@dataclass(slots=True)
class VoiceCall:
    session_id: str
    agent: RealtimeAgentSession
    dialect: Dialect = CURRENT
    pc: RTCPeerConnection | None = None
    ws: web.WebSocketResponse | None = None
    channel: Any = None
    outbox: list[str] = field(default_factory=list)
    # WebSocket only: events wait here for the writer task, which sends them in order.
    queue: asyncio.Queue[str] | None = None
    tasks: set[asyncio.Task] = field(default_factory=set)
    closed: bool = False
    # Where and how to stop the paid session when the call ends.
    control_url: str = ""
    token: str = ""

    def send(self, event: dict[str, Any]) -> None:
        said = self.dialect.write(event)
        if said is None:
            return
        payload = json.dumps(said)
        if self.queue is not None:
            self.queue.put_nowait(payload)
        elif self.channel is not None and self.channel.readyState == "open":
            self.channel.send(payload)
        else:
            self.outbox.append(payload)

    def flush(self) -> None:
        while self.outbox and self.channel is not None and self.channel.readyState == "open":
            self.channel.send(self.outbox.pop(0))

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with suppress(Exception):
            await self.agent.close()
        for task in list(self.tasks):
            task.cancel()
        for task in list(self.tasks):
            with suppress(asyncio.CancelledError, Exception):
                await task
        if self.pc is not None:
            with suppress(Exception):
                await self.pc.close()
        if self.ws is not None and not self.ws.closed:
            with suppress(Exception):
                await self.ws.close(code=WSCloseCode.OK, message=b"call ended")


@dataclass(slots=True)
class Engines:
    stt: SpeechToText
    llm: ChatModel
    tts: TextToSpeech


def _cors(settings: RunnerSettings) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": settings.cors_origin,
        "Access-Control-Allow-Headers": "Authorization, Content-Type, Livepeer-Session-Id",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Expose-Headers": "Location",
    }


def _error(status: int, code: str, message: str, param: str | None = None) -> web.Response:
    return web.json_response(
        {"error": {"type": "invalid_request_error", "code": code, "message": message, "param": param}},
        status=status,
    )


@web.middleware
async def _cors_middleware(request: web.Request, handler):
    settings: RunnerSettings = request.app["settings"]
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=_cors(settings))
    response = await handler(request)
    if not response.prepared:  # a finished WebSocket has already sent its headers
        response.headers.update(_cors(settings))
    return response


def _session_id(request: web.Request) -> str:
    # Through the orchestrator every request carries the reserved session id.
    # Direct (unregistered) use gets a fresh id per minted session.
    return request.headers.get("Livepeer-Session-Id", "").strip() or f"local-{uuid.uuid4().hex[:12]}"


def _origin(url: str) -> str:
    parts = urlsplit(url if "://" in url else f"https://{url}")
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme and parts.netloc else ""


def _session_control(request: web.Request) -> tuple[str, str]:
    """The orchestrator's stop address and token for this session, if trusted.

    The runner later POSTs to this URL, so a header naming any other origin
    than the orchestrator's is ignored.
    """
    control = request.headers.get("Livepeer-Session-Control", "").strip()
    if not control:
        return "", ""
    app = request.app
    origin = _origin(control)
    allowed = set(app["settings"].control_origins)
    # The orchestrator reports the URL runners should use for callbacks in its
    # heartbeat reply; the SDK keeps it here, and the control address is built on it.
    registered = getattr(app.get("registration"), "orchestrator_url", "")
    if isinstance(registered, str) and registered:
        allowed.add(_origin(registered))
    if origin not in allowed:
        if origin not in app["ignored_origins"]:
            app["ignored_origins"].add(origin)
            log.warning(
                "ignoring session control at %s: not the orchestrator's origin or in --control-origin; "
                "this session will not be stopped at hangup",
                origin or "an invalid URL",
            )
        return "", ""
    return control, request.headers.get("Livepeer-Session-Token", "").strip()


async def _stop_paid_session(control_url: str, token: str) -> None:
    from types import SimpleNamespace

    from livepeer_gateway.live_runner import stop_runner_session

    headers = {"Livepeer-Session-Control": control_url, "Livepeer-Session-Token": token}
    await stop_runner_session(SimpleNamespace(headers=headers))


def _occupied(app: web.Application) -> int:
    _sweep(app)
    return len(app["calls"]) + len(app["pending"])


def _sweep(app: web.Application) -> None:
    now = time.time()
    for secret, pending in list(app["pending"].items()):
        if pending.expires_at <= now:
            del app["pending"][secret]


async def _json_object(request: web.Request) -> dict[str, Any]:
    try:
        body = json.loads(await request.read() or b"{}")
    except ValueError:
        raise EventError("invalid_json", "request body must be JSON") from None
    if not isinstance(body, dict):
        raise EventError("invalid_body", "request body must be a JSON object")
    return body


def _slot_refusal(app: web.Application, session_id: str) -> web.Response | None:
    """Why this session can't set up a call now. Asking again voids its earlier secret."""
    if session_id in app["calls"]:
        return _error(409, "session_active", "this session already has a connected call")
    for secret, pending in list(app["pending"].items()):
        if pending.session_id == session_id:
            del app["pending"][secret]
    if _occupied(app) >= app["settings"].capacity:
        return _error(503, "capacity_unavailable", "runner is at capacity")
    return None


def _mint(
    request: web.Request, session_id: str, config: SessionConfig, dialect: Dialect, ttl_s: float
) -> PendingSession:
    control_url, token = _session_control(request)
    pending = PendingSession(
        session_id=session_id,
        config=config,
        secret=f"ek_{secrets.token_urlsafe(24)}",
        expires_at=time.time() + ttl_s,
        dialect=dialect,
        control_url=control_url,
        token=token,
    )
    request.app["pending"][pending.secret] = pending
    return pending


def _secret_ttl(raw: Any, limit_s: float) -> float:
    """What the client asked for, up to the runner's own limit: a secret holds a call's slot."""
    if raw is None:
        return limit_s
    if not isinstance(raw, dict):
        raise EventError("invalid_type", "expires_after must be an object", "expires_after")
    seconds = raw.get("seconds")
    if seconds is None:
        return limit_s
    low, high = SECRET_TTL_RANGE
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not low <= seconds <= high:
        message = f"expires_after.seconds must be a whole number in [{low}, {high}]"
        raise EventError("invalid_value", message, "expires_after.seconds")
    return min(float(seconds), limit_s)


async def _handle_client_secrets(request: web.Request) -> web.Response:
    app = request.app
    settings: RunnerSettings = app["settings"]
    engines: Engines = app["engines"]
    session_id = _session_id(request)
    if (refusal := _slot_refusal(app, session_id)) is not None:
        return refusal
    try:
        body = await _json_object(request)
        ttl_s = _secret_ttl(body.get("expires_after"), settings.secret_ttl_s)
        wanted = body.get("session", {})
        config = apply_session_update(settings.defaults, wanted, engines.tts.voices())
    except EventError as exc:
        return _error(400, exc.code, exc.message, exc.param)
    pending = _mint(request, session_id, config, CURRENT, ttl_s)
    return web.json_response(
        {
            "value": pending.secret,
            "expires_at": int(pending.expires_at),
            "session": config.to_json(session_id=session_id, stt_model=engines.stt.name),
            "ice_servers": list(settings.ice_servers),
        }
    )


async def _handle_session(request: web.Request) -> web.Response:
    """Set up a call for a client of OpenAI's retired beta."""
    app = request.app
    settings: RunnerSettings = app["settings"]
    engines: Engines = app["engines"]
    session_id = _session_id(request)
    if (refusal := _slot_refusal(app, session_id)) is not None:
        return refusal
    try:
        body = await _json_object(request) if request.method == "POST" else dict(request.query)
        wanted = beta.read_settings(body)
        config = apply_session_update(settings.defaults, wanted, engines.tts.voices())
    except EventError as exc:
        error = beta.write_error(exc)
        return _error(400, error.code, error.message, error.param)
    pending = _mint(request, session_id, config, BETA, settings.secret_ttl_s)
    session = config.to_json(session_id=session_id, stt_model=engines.stt.name)
    return web.json_response(
        {
            **beta.write_session(session),
            "client_secret": {"value": pending.secret, "expires_at": int(pending.expires_at)},
            "ice_servers": list(settings.ice_servers),
        }
    )


def _bearer(request: web.Request) -> str:
    """The client secret: ``Authorization: Bearer``, else the ``client_secret`` query
    parameter. A proxy that authenticates its own caller (livepeer-builder's session
    proxy) drops ``Authorization`` but passes the query as written."""
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.query.get(SECRET_QUERY, "").strip()


def _ice_configuration(settings: RunnerSettings) -> RTCConfiguration:
    servers = [
        RTCIceServer(
            urls=server["urls"],
            username=server.get("username"),
            credential=server.get("credential"),
        )
        for server in settings.ice_servers
    ]
    return RTCConfiguration(iceServers=servers)


async def _pump_audio(call: VoiceCall, track) -> None:
    resample = InboundResampler()
    try:
        while True:
            frame = await track.recv()
            call.agent.feed_audio(resample(frame))
    except (MediaStreamError, asyncio.CancelledError):
        pass
    except Exception:
        log.exception("inbound audio failed session=%s", call.session_id)


def _attach_channel(call: VoiceCall, channel) -> None:
    if channel.label != EVENTS_CHANNEL:
        log.info("ignoring data channel %r session=%s", channel.label, call.session_id)
        return
    call.channel = channel

    @channel.on("open")
    def _on_open() -> None:
        call.flush()

    @channel.on("message")
    def _on_message(message: Any) -> None:
        try:
            event = json.loads(message)
        except (TypeError, json.JSONDecodeError):
            call.agent.emit_error(EventError("invalid_json", "events must be JSON text"))
            return
        call.spawn(call.agent.handle_event(call.dialect.read(event)))

    if channel.readyState == "open":
        call.flush()


async def _handle_realtime(request: web.Request) -> web.Response:
    app = request.app
    settings: RunnerSettings = app["settings"]
    engines: Engines = app["engines"]
    if request.content_type != "application/sdp":
        return _error(415, "unsupported_media_type", "body must be application/sdp")
    _sweep(app)
    pending: PendingSession | None = app["pending"].pop(_bearer(request), None)
    if pending is None:
        return _error(401, "invalid_client_secret", "missing, expired or already used client secret")
    header_session = request.headers.get("Livepeer-Session-Id", "").strip()
    if header_session and header_session != pending.session_id:
        return _error(403, "session_mismatch", "client secret belongs to a different session")
    # read() waits for the whole body; content.read(n) can return one chunk of a
    # chunked upload (the orchestrator proxy streams bodies) and truncate the SDP.
    if (request.content_length or 0) > MAX_SDP_BYTES:
        return _error(413, "sdp_too_large", "offer SDP is too large")
    raw = await request.read()
    if len(raw) > MAX_SDP_BYTES:
        return _error(413, "sdp_too_large", "offer SDP is too large")
    offer = raw.decode("utf-8", "replace")
    if "m=audio" not in offer:
        return _error(400, "invalid_sdp", "offer must include an audio m-line")

    pc = RTCPeerConnection(_ice_configuration(settings))
    call: VoiceCall | None = None

    def _send(event: dict[str, Any]) -> None:
        if call is not None:
            call.send(event)

    agent = RealtimeAgentSession(
        session_id=pending.session_id,
        config=pending.config,
        stt=engines.stt,
        llm=engines.llm,
        tts=engines.tts,
        send=_send,
        policy=pending.dialect.policy,
    )
    control_url, token = _session_control(request)
    call = VoiceCall(
        session_id=pending.session_id,
        pc=pc,
        agent=agent,
        dialect=pending.dialect,
        control_url=control_url or pending.control_url,
        token=token or pending.token,
    )
    app["calls"][pending.session_id] = call

    @pc.on("datachannel")
    def _on_datachannel(channel) -> None:
        _attach_channel(call, channel)

    @pc.on("track")
    def _on_track(track) -> None:
        if track.kind == "audio":
            call.spawn(_pump_audio(call, track))

    @pc.on("connectionstatechange")
    async def _on_state() -> None:
        log.info("session=%s connection=%s", call.session_id, pc.connectionState)
        if pc.connectionState in ("failed", "closed"):
            await _end_call(app, call.session_id)

    try:
        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
        pc.addTrack(agent.track)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
    except Exception as exc:
        log.exception("SDP negotiation failed session=%s", pending.session_id)
        # The caller may mint a new secret and retry, so the paid session stays.
        await _end_call(app, pending.session_id, stop_session=False)
        return _error(400, "invalid_sdp", f"could not negotiate offer: {str(exc)[:200]}")
    agent.start()
    log.info("call started session=%s voice=%s", pending.session_id, pending.config.voice)
    return web.Response(
        status=201,
        text=pc.localDescription.sdp,
        content_type="application/sdp",
        headers={"Location": f"/realtime/{pending.session_id}"},
    )


def _ws_secret(request: web.Request) -> str:
    """Bearer header or ``client_secret`` query, else OpenAI's browser key subprotocol."""
    bearer = _bearer(request)
    if bearer:
        return bearer
    for protocol in request.headers.get("Sec-WebSocket-Protocol", "").split(","):
        protocol = protocol.strip()
        if protocol.startswith(WS_SECRET_PROTOCOL):
            return protocol[len(WS_SECRET_PROTOCOL) :]
    return ""


async def _write_events(call: VoiceCall) -> None:
    """Send queued events to the socket in order until it closes."""
    assert call.ws is not None and call.queue is not None
    try:
        while True:
            await call.ws.send_str(await call.queue.get())
    except ConnectionError:
        pass  # caller went away; the read loop ends the call
    except Exception:
        log.exception("websocket writer failed session=%s", call.session_id)


async def _handle_realtime_ws(request: web.Request) -> web.StreamResponse:
    app = request.app
    engines: Engines = app["engines"]
    ws = web.WebSocketResponse(
        protocols=(WS_PROTOCOL,), heartbeat=WS_HEARTBEAT_S, max_msg_size=MAX_WS_MESSAGE_BYTES
    )
    if not ws.can_prepare(request).ok:
        return _error(426, "upgrade_required", "GET /realtime is a WebSocket upgrade; POST an SDP offer for WebRTC")
    # Auth fails as plain HTTP, before the upgrade, so clients see the status code.
    _sweep(app)
    pending: PendingSession | None = app["pending"].pop(_ws_secret(request), None)
    if pending is None:
        return _error(401, "invalid_client_secret", "missing, expired or already used client secret")
    header_session = request.headers.get("Livepeer-Session-Id", "").strip()
    if header_session and header_session != pending.session_id:
        return _error(403, "session_mismatch", "client secret belongs to a different session")
    await ws.prepare(request)

    call: VoiceCall | None = None

    def _send(event: dict[str, Any]) -> None:
        if call is not None:
            call.send(event)

    agent = RealtimeAgentSession(
        session_id=pending.session_id,
        config=pending.config,
        stt=engines.stt,
        llm=engines.llm,
        tts=engines.tts,
        send=_send,
        transport="websocket",
        policy=pending.dialect.policy,
    )
    control_url, token = _session_control(request)
    call = VoiceCall(
        session_id=pending.session_id,
        agent=agent,
        dialect=pending.dialect,
        ws=ws,
        queue=asyncio.Queue(),
        control_url=control_url or pending.control_url,
        token=token or pending.token,
    )
    app["calls"][pending.session_id] = call
    call.spawn(_write_events(call))
    agent.start()
    log.info("call started session=%s transport=websocket voice=%s", pending.session_id, pending.config.voice)
    try:
        async for message in ws:
            if message.type == WSMsgType.TEXT:
                try:
                    event = json.loads(message.data)
                except json.JSONDecodeError:
                    agent.emit_error(EventError("invalid_json", "events must be JSON text"))
                    continue
                # Handled inline, not spawned, so appends reach the VAD in order.
                # Generation runs in the agent's own tasks, so this returns quickly.
                await agent.handle_event(call.dialect.read(event))
            elif message.type == WSMsgType.BINARY:
                agent.emit_error(EventError("invalid_event", "send events as JSON text frames"))
    finally:
        # A hangup or release may already have ended this call (and a new one may
        # hold the session id), so only end the call if it is still ours.
        if app["calls"].get(pending.session_id) is call:
            await _end_call(app, pending.session_id)
        else:
            await call.close()
    return ws


async def _end_call(app: web.Application, session_id: str, *, stop_session: bool = True) -> None:
    call: VoiceCall | None = app["calls"].pop(session_id, None)
    if call is None:
        return
    await call.close()
    log.info("call ended session=%s stats=%s", session_id, call.agent.stats)
    # One call per paid session: stop it at the orchestrator so payment ends now,
    # not when the reservation holder notices or the idle timer fires.
    if stop_session and app["settings"].stop_session_on_hangup and call.control_url:
        try:
            await app["stop_session"](call.control_url, call.token)
            log.info("stopped paid session=%s", session_id)
        except Exception as exc:
            log.warning("could not stop paid session=%s: %s", session_id, exc)


async def _handle_hangup(request: web.Request) -> web.Response:
    session_id = request.match_info["session_id"]
    header_session = request.headers.get("Livepeer-Session-Id", "").strip()
    if header_session and header_session != session_id:
        return _error(403, "session_mismatch", "cannot end a different session")
    if session_id not in request.app["calls"]:
        return _error(404, "session_not_found", "no active call for this session")
    await _end_call(request.app, session_id)
    return web.json_response({"session": session_id, "status": "ended"})


async def _on_session_release(app: web.Application, event: Any) -> None:
    session_id = getattr(event, "session_id", "") or ""
    for secret, pending in list(app["pending"].items()):
        if pending.session_id == session_id:
            del app["pending"][secret]
    if session_id in app["calls"]:
        log.info("orchestrator released session %s; hanging up", session_id)
        await _end_call(app, session_id, stop_session=False)


async def _handle_status(request: web.Request) -> web.Response:
    app = request.app
    settings: RunnerSettings = app["settings"]
    engines: Engines = app["engines"]
    return web.json_response(
        {
            "app": settings.app_id,
            "protocol": "openai-realtime-webrtc",
            "transports": TRANSPORTS,
            "capacity": settings.capacity,
            "available": max(0, settings.capacity - _occupied(app)),
            "engines": {"stt": engines.stt.name, "llm": engines.llm.name, "tts": engines.tts.name},
            "voices": engines.tts.voices(),
            "defaults": settings.defaults.to_json(session_id="", stt_model=engines.stt.name),
            "sessions": [call.agent.describe() for call in app["calls"].values()],
        }
    )


async def _handle_healthz(request: web.Request) -> web.Response:
    app = request.app
    settings: RunnerSettings = app["settings"]
    return web.json_response({"ok": True, "app": settings.app_id, "available": settings.capacity - _occupied(app)})


async def _handle_openapi(request: web.Request) -> web.Response:
    # A free control-plane GET: the published document's exact bytes, never a
    # metered inference call. The same bytes are what the site ships.
    engines: Engines = request.app["engines"]
    return web.Response(
        body=document_bytes(voice_document(engines.tts.voices())),
        content_type="application/openapi+json",
    )


async def _sweeper(app: web.Application) -> None:
    while True:
        await asyncio.sleep(PENDING_SWEEP_S)
        _sweep(app)


def build_app(
    engines: Engines,
    settings: RunnerSettings,
    *,
    on_startup: Callable[[web.Application], Any] | None = None,
    on_cleanup: Callable[[web.Application], Any] | None = None,
    stop_session: Callable[[str, str], Awaitable[None]] | None = None,
) -> web.Application:
    app = web.Application(
        middlewares=[_cors_middleware],
        client_max_size=1024 * 1024,
        handler_args={"max_line_size": HEADER_LIMIT_BYTES, "max_field_size": HEADER_LIMIT_BYTES},
    )
    app["engines"] = engines
    app["settings"] = settings
    app["pending"] = {}
    app["calls"] = {}
    app["ignored_origins"] = set()
    app["stop_session"] = stop_session or _stop_paid_session

    async def _start(app: web.Application) -> None:
        app["sweeper"] = asyncio.create_task(_sweeper(app))
        if on_startup is not None:
            await on_startup(app)

    async def _stop(app: web.Application) -> None:
        app["sweeper"].cancel()
        with suppress(asyncio.CancelledError):
            await app["sweeper"]
        for session_id in list(app["calls"]):
            await _end_call(app, session_id)
        if on_cleanup is not None:
            await on_cleanup(app)

    app.on_startup.append(_start)
    app.on_cleanup.append(_stop)
    app.router.add_post("/realtime/client_secrets", _handle_client_secrets)
    app.router.add_post("/session", _handle_session)
    app.router.add_get("/session", _handle_session)
    app.router.add_post("/realtime", _handle_realtime)
    app.router.add_get("/realtime", _handle_realtime_ws)
    app.router.add_delete("/realtime/{session_id}", _handle_hangup)
    app.router.add_get("/status", _handle_status)
    app.router.add_get("/healthz", _handle_healthz)
    app.router.add_get("/openapi.json", _handle_openapi)
    app.router.add_route("OPTIONS", "/{tail:.*}", _handle_healthz)
    return app


def parse_ice_servers(raw: str) -> tuple[dict[str, Any], ...]:
    """JSON list of RTCIceServer dicts, or comma-separated stun:/turn: URLs."""
    raw = raw.strip()
    if not raw:
        return ()
    if raw.startswith("["):
        servers = json.loads(raw)
        if not isinstance(servers, list) or not all(isinstance(s, dict) and s.get("urls") for s in servers):
            raise ValueError("ICE servers JSON must be a list of objects with urls")
        return tuple(servers)
    return tuple({"urls": url.strip()} for url in raw.split(",") if url.strip())


def _parse_args() -> argparse.Namespace:
    env = os.environ.get
    parser = argparse.ArgumentParser(description="ComfyStream realtime voice-agent live-runner.")
    parser.add_argument("--orchestrator", default=env("LIVEPEER_ORCH_URL", ""), help="Empty serves without registering.")
    parser.add_argument("--orchSecret", default=env("LIVEPEER_ORCH_SECRET", ""))
    parser.add_argument("--runner-url", default=env("LIVEPEER_RUNNER_URL", f"http://127.0.0.1:{DEFAULT_PORT}"))
    parser.add_argument("--app-id", default=env("LIVEPEER_APP_ID", DEFAULT_APP_ID))
    parser.add_argument(
        "--openapi-url",
        default=env("VOICE_OPENAPI_URL", ""),
        help="Published address of this app's OpenAPI document, advertised in discovery.",
    )
    parser.add_argument("--host", default=env("VOICE_RUNNER_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(env("VOICE_RUNNER_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--price", type=float, default=float(env("VOICE_RUNNER_PRICE", "0.001")), help="USD per hour.")
    parser.add_argument("--capacity", type=int, default=int(env("VOICE_RUNNER_CAPACITY", "1")))
    parser.add_argument("--secret-ttl", type=float, default=float(env("VOICE_SECRET_TTL_S", "60")))
    parser.add_argument("--ice-servers", default=env("VOICE_ICE_SERVERS", "stun:stun.l.google.com:19302"))
    parser.add_argument("--cors-origin", default=env("VOICE_CORS_ORIGIN", "*"))
    parser.add_argument(
        "--stop-session-on-hangup",
        action=argparse.BooleanOptionalAction,
        default=env("VOICE_STOP_SESSION_ON_HANGUP", "1") != "0",
        help="Stop the paid session at the orchestrator when its call ends.",
    )
    parser.add_argument(
        "--control-origin",
        default=env("VOICE_CONTROL_ORIGINS", ""),
        help="Extra comma-separated origins allowed in Livepeer-Session-Control (the orchestrator's is always allowed).",
    )
    parser.add_argument("--llm-url", default=env("VOICE_LLM_URL", "http://127.0.0.1:8000/v1"), help="OpenAI-compatible base URL.")
    parser.add_argument("--llm-model", default=env("VOICE_LLM_MODEL", ""))
    parser.add_argument("--stt-model", default=env("VOICE_STT_MODEL", "large-v3-turbo"))
    parser.add_argument("--stt-device", default=env("VOICE_STT_DEVICE", "cuda"), help="cpu, cuda or cuda:N.")
    parser.add_argument("--stt-compute-type", default=env("VOICE_STT_COMPUTE_TYPE", "float16"))
    parser.add_argument("--tts-model", default=env("VOICE_TTS_MODEL", "/workspace/models/kokoro/kokoro-v1.0.onnx"))
    parser.add_argument("--tts-voices", default=env("VOICE_TTS_VOICES", "/workspace/models/kokoro/voices-v1.0.bin"))
    parser.add_argument("--tts-device", default=env("VOICE_TTS_DEVICE", "cpu"), help="Kokoro device: cpu, cuda or cuda:N.")
    parser.add_argument(
        "--qwen-tts-device",
        default=env("VOICE_QWEN_TTS_DEVICE", "cuda:0"),
        help="Torch device for Qwen3 TTS (VOICE_QWEN_TTS_PATH), e.g. cuda:1 to keep it off the STT GPU.",
    )
    parser.add_argument("--voice", default=env("VOICE_DEFAULT_VOICE", "alloy"))
    parser.add_argument("--instructions", default=env("VOICE_INSTRUCTIONS", DEFAULT_INSTRUCTIONS))
    parser.add_argument("--skip-warmup", action="store_true")
    return parser.parse_args()


async def _warmup(engines: Engines, voice: str) -> None:
    started = time.monotonic()
    await engines.tts.synthesize(WARMUP_TEXT, voice)
    await engines.stt.transcribe(np.zeros(16000, dtype=np.int16))
    log.info("engines warm in %.1fs", time.monotonic() - started)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args()
    published_document = openapi_link(args.openapi_url)
    if not args.llm_model:
        raise SystemExit("--llm-model / VOICE_LLM_MODEL is required (model served at --llm-url)")
    stt = FasterWhisperSTT(args.stt_model, device=args.stt_device, compute_type=args.stt_compute_type)
    if qwen_path := os.environ.get("VOICE_QWEN_TTS_PATH"):
        from comfystream.voice.qwen_speech import QwenSpeech
        tts = QwenSpeech(qwen_path, device=args.qwen_tts_device)
    else:
        tts = KokoroTTS(args.tts_model, args.tts_voices, device=args.tts_device)
    llm = OpenAICompatibleChat(args.llm_url, args.llm_model, api_key=os.environ.get("VOICE_LLM_API_KEY", ""))
    engines = Engines(stt=stt, llm=llm, tts=tts)
    settings = RunnerSettings(
        app_id=args.app_id,
        capacity=args.capacity,
        secret_ttl_s=args.secret_ttl,
        ice_servers=parse_ice_servers(args.ice_servers),
        cors_origin=args.cors_origin,
        stop_session_on_hangup=args.stop_session_on_hangup,
        control_origins=tuple(
            origin
            for origin in (_origin(url.strip()) for url in [args.orchestrator, *args.control_origin.split(",")])
            if origin
        ),
        defaults=SessionConfig(model=args.llm_model, instructions=args.instructions, voice=args.voice),
    )

    async def _on_startup(app: web.Application) -> None:
        await asyncio.to_thread(stt.load)
        await asyncio.to_thread(tts.load)
        await llm.start()
        if args.voice not in tts.voices():
            raise SystemExit(f"--voice {args.voice!r} is not one of {tts.voices()}")
        if not args.skip_warmup:
            await _warmup(engines, args.voice)
        app["registration"] = None
        if not args.orchestrator:
            log.info("serving %s without registration on :%s", args.app_id, args.port)
            return
        from livepeer_gateway.live_runner import register_runner

        from comfystream.realtime.gpu import pinned_gpu

        async def _release(event: Any) -> None:
            await _on_session_release(app, event)

        metadata = json.dumps(
            {
                "protocol": "openai-realtime-webrtc",
                "transports": TRANSPORTS,
                "inputs": ["audio", "text"],
                "outputs": ["audio", "text"],
                "llm": args.llm_model,
                "stt": args.stt_model,
                "tts": tts.name,
                "surfaces": ["session", "realtime", "status"],
                # A WebRTC call's media bypasses the session proxy: whoever holds the
                # session requests this path through it to keep the session alive.
                "keepalive": "/healthz",
            },
            separators=(",", ":"),
        )
        app["registration"] = await register_runner(  # Livepeer: 1
            args.orchestrator,
            secret=args.orchSecret,
            runner_url=args.runner_url,
            app=args.app_id,
            mode="persistent",
            capacity=args.capacity,
            price=args.price,
            currency="usd",
            unit="hour",
            metadata=metadata,
            gpu=pinned_gpu(),
            on_session_release=_release,  # Livepeer: 2
            **published_document,
        )
        log.info(
            "registered app=%s runner_id=%s orchestrator=%s runner_url=%s",
            args.app_id,
            app["registration"].runner_id,
            args.orchestrator,
            args.runner_url,
        )

    async def _on_cleanup(app: web.Application) -> None:
        with suppress(Exception):
            await llm.close()
        registration = app.get("registration")
        if registration is not None:
            with suppress(Exception):
                await registration.close()  # Livepeer: 3

    app = build_app(engines, settings, on_startup=_on_startup, on_cleanup=_on_cleanup)
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
