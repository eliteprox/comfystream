"""The voice agent's OpenAPI document says what the runner does.

The document is written by hand, so these tests compare it with the runner's
routes, the events it handles and sends, and the settings it accepts.
"""

import ast
import asyncio
import inspect
import json
import textwrap

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer
from jsonschema import Draft202012Validator
from openapi_spec_validator import OpenAPIV31SpecValidator, validate
from test_voice_agent import FakeSTT, FakeTTS, ScriptedLLM, make_session, settle, silence, tone

from comfystream.openapi.voice import CLIENT_EVENTS, SERVER_EVENTS, voice_document
from comfystream.server.voice_runner import Engines, RunnerSettings, build_app
from comfystream.voice import protocol
from comfystream.voice.agent import RealtimeAgentSession
from comfystream.voice.audio import encode_audio
from comfystream.voice.engines import LlmDelta, ToolCall
from comfystream.voice.settings import (
    EventError,
    SessionConfig,
    apply_session_update,
    response_request,
)

VOICES = FakeTTS().voices()
DOCUMENT = voice_document(VOICES)
# Served but not documented: the GET alias of POST /session can't carry structured
# settings, and the document doesn't describe its own address.
UNDOCUMENTED = {("GET", "/session"), ("GET", "/openapi.json")}


def _strict(node):
    """The same schemas, refusing fields they don't name, to catch undocumented ones."""
    if isinstance(node, list):
        return [_strict(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: _strict(value) for key, value in node.items()}
    if out.get("type") == "object" and isinstance(out.get("properties"), dict):
        out.setdefault("additionalProperties", False)
    return out


def _validator(schema, document):
    return Draft202012Validator({**schema, "components": document["components"]})


def _named(name, document=DOCUMENT):
    return _validator({"$ref": f"#/components/schemas/{name}"}, document)


def _openai_schema():
    """What OpenAI's own client says a server event is, where that client is installed."""
    try:
        from openai.types.realtime import RealtimeServerEvent
        from pydantic import TypeAdapter
    except ImportError:
        return None
    return TypeAdapter(RealtimeServerEvent)


OPENAI = _openai_schema()
STRICT = {"components": _strict(DOCUMENT["components"])}
SETTINGS = _named("SessionSettings")
REPLY = _named("ResponseSettings")
WIRE_RATE = protocol.AUDIO_FORMATS["audio/pcm"]


def _app(**settings):
    engines = Engines(stt=FakeSTT([]), llm=ScriptedLLM([]), tts=FakeTTS())
    return build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm"), **settings))


def test_document_is_valid_openapi():
    validate(DOCUMENT, cls=OpenAPIV31SpecValidator)
    validate(voice_document(), cls=OpenAPIV31SpecValidator)


def test_operations_are_the_runners_routes():
    served = {
        (route.method, route.resource.canonical)
        for route in _app().router.routes()
        if route.method not in ("HEAD", "OPTIONS")
    }
    documented = {
        (method.upper(), path)
        for path, operations in DOCUMENT["paths"].items()
        for method in operations
    }
    assert documented == served - UNDOCUMENTED
    assert UNDOCUMENTED <= served


def test_event_types_are_the_agents():
    tree = ast.parse(textwrap.dedent(inspect.getsource(RealtimeAgentSession)))
    sent = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "emit"
    }
    dispatch = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_dispatch"
    )
    handled = {
        node.comparators[0].value
        for node in ast.walk(dispatch)
        if isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Name)
        and node.left.id == "kind"
    }
    assert set(SERVER_EVENTS) == sent
    assert set(CLIENT_EVENTS) == handled


class _Call:
    """An agent session that checks every event, both ways, against the document."""

    def __init__(self, transport, *, transcripts=(), scripts=(), stt=None, llm=None):
        self.session, _ = make_session(
            stt or FakeSTT(transcripts), llm or ScriptedLLM(scripts), transport=transport
        )
        self.received = []
        self.sent = []
        self.session._send = self._receive
        self.session.start()

    def _receive(self, event):
        event = json.loads(json.dumps(event))  # the agent changes its items afterwards
        _named("ServerEvent", STRICT).validate(event)
        if OPENAI is not None:
            OPENAI.validate_python(event)
        self.received.append(event)

    async def send(self, kind, **fields):
        event = {"type": kind, **fields}
        _named("ClientEvent", STRICT).validate(event)
        self.sent.append(event)
        await self.session.handle_event(event)

    async def say(self, text):
        content = [{"type": "input_text", "text": text}]
        item = {"type": "message", "role": "user", "content": content}
        await self.send("conversation.item.create", item=item)

    def errors(self):
        return [event["error"]["code"] for event in self.received if event["type"] == "error"]


def test_events_match_their_schemas_on_both_transports():
    class BrokenSTT(FakeSTT):
        async def transcribe(self, pcm16k, language=None):
            raise RuntimeError("no model")

    class BrokenLLM:
        name = "broken"

        async def stream(self, *args, **kwargs):
            raise RuntimeError("LLM returned HTTP 500")
            yield  # pragma: no cover

    async def webrtc():
        tool = ToolCall(call_id="call_1", name="get_weather", arguments='{"location":"Antwerp"}')
        usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        scripts = [
            [LlmDelta(tool_calls=[tool])],
            [LlmDelta(text="It is sunny."), LlmDelta(usage=usage)],
            [LlmDelta(text="One. "), LlmDelta(text="Two. ")],
        ]
        call = _Call("webrtc", transcripts=["weather in antwerp", ""], scripts=scripts)
        tools = [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}]
        await call.send("session.update", event_id="mine", session={"tools": tools})
        for _ in range(2):  # the second turn has no words, so its item is deleted
            call.session.feed_audio(np.concatenate([silence(0.3), tone(0.8), silence(0.7)]))
            await settle(call.session)
        output = {"type": "function_call_output", "call_id": "call_1", "output": "sunny"}
        await call.send("conversation.item.create", item=output, previous_item_id=None)
        await call.send("response.create")
        await settle(call.session)
        while call.session.track.playing:
            await call.session.track.recv()
        await call.send("response.create", response={"temperature": 0.2})
        await settle(call.session)
        await call.send("output_audio_buffer.clear")
        assert call.errors() == []
        return call

    async def websocket():
        scripts = [[LlmDelta(text="One two. Three four.")], [LlmDelta(text="Plain text.")]]
        call = _Call("websocket", transcripts=["by hand", "recorded"], scripts=scripts)
        await call.say("count")
        await call.send("response.create")
        await settle(call.session)
        user, reply = (item["id"] for item in call.session.items)
        await call.send("conversation.item.retrieve", item_id=reply)
        await call.send("conversation.item.truncate", item_id=reply, audio_end_ms=100)
        await call.send("conversation.item.delete", item_id=user)
        await call.send(
            "session.update",
            session={"output_modalities": ["text"], **hearing(turn_detection=None)},
        )
        audio = encode_audio(np.zeros(WIRE_RATE, dtype=np.int16))
        await call.send("input_audio_buffer.append", audio=audio)
        await call.send("input_audio_buffer.clear")
        await call.send("input_audio_buffer.append", audio=audio)
        await call.send("input_audio_buffer.commit")
        recording = {"type": "input_audio", "audio": audio}
        item = {"type": "message", "role": "user", "content": [recording]}
        await call.send("conversation.item.create", item=item)
        await call.send("response.create", response={"input": [], "metadata": {"topic": "x"}})
        await settle(call.session)
        assert call.errors() == []
        await call.send("response.cancel", event_id="mine")
        assert call.errors() == ["response_cancel_not_active"]
        return call

    async def failures():
        unheard = _Call("webrtc", stt=BrokenSTT([]))
        unheard.session.feed_audio(np.concatenate([tone(0.8), silence(0.7)]))
        await settle(unheard.session)
        unanswered = _Call("webrtc", llm=BrokenLLM())
        await unanswered.send("response.create")
        await settle(unanswered.session)
        assert unanswered.errors() == ["generation_failed"]
        return [unheard, unanswered]

    async def run():
        return [await webrtc(), await websocket(), *await failures()]

    calls = asyncio.run(run())
    assert {event["type"] for call in calls for event in call.received} == set(SERVER_EVENTS)
    assert {event["type"] for call in calls for event in call.sent} == set(CLIENT_EVENTS)


async def _checked(response, path, method):
    """The body, after checking that the document allows this status with this body."""
    documented = DOCUMENT["paths"][path][method]["responses"]
    assert str(response.status) in documented, (path, response.status)
    schema = documented[str(response.status)]["content"]["application/json"]["schema"]
    body = await response.json()
    _validator(_strict(schema), STRICT).validate(body)
    return body


def test_http_answers_match_their_schemas():
    async def run():
        turn = {"urls": ["turn:turn.test"], "username": "u", "credential": "turn-password"}
        app = _app(ice_servers=(turn,))
        async with TestClient(TestServer(app)) as client:
            one, two = ({"Livepeer-Session-Id": name} for name in ("s1", "s2"))
            sdp = {"Content-Type": "application/sdp"}

            mint = "/realtime/client_secrets"
            for path, settings, param in (
                ("/session", {"speed": 9}, "speed"),
                (
                    mint,
                    {"session": {"audio": {"output": {"speed": 9}}}},
                    "session.audio.output.speed",
                ),
            ):
                bad = await client.post(path, json=settings, headers=one)
                assert (await _checked(bad, path, "post"))["error"]["param"] == param
                minted = await client.post(path, headers=one)
                assert (await _checked(minted, path, "post"))["ice_servers"] == [turn]
                full = await client.post(path, headers=two)
                assert full.status == 503 and await _checked(full, path, "post")

            async def _secret():
                return (await (await client.post(mint, headers=one)).json())["value"]

            for status, data, headers in (
                (415, "v=0", {"Content-Type": "text/plain"}),
                (401, "v=0", sdp),
                (413, "v" * (protocol.MAX_SDP_BYTES + 1), None),
                (400, "v=0", None),
            ):
                if headers is None:
                    secret = await _secret()
                    headers = {**sdp, "Authorization": f"Bearer {secret}"}
                refused = await client.post("/realtime", data=data, headers=headers)
                assert refused.status == status and await _checked(refused, "/realtime", "post")

            plain = await client.get("/realtime")
            assert plain.status == 426 and await _checked(plain, "/realtime", "get")

            # The secret goes where the document's security schemes say it can.
            schemes = DOCUMENT["components"]["securitySchemes"]
            for scheme in DOCUMENT["paths"]["/realtime"]["get"]["security"]:
                (name,) = scheme
                secret = await _secret()
                if schemes[name].get("scheme") == "bearer":
                    options = {"headers": {"Authorization": f"Bearer {secret}"}}
                elif schemes[name]["in"] == "query":
                    options = {"params": {schemes[name]["name"]: secret}}
                else:
                    offered = (protocol.WS_PROTOCOL, protocol.WS_SECRET_PROTOCOL + secret)
                    options = {"protocols": offered}
                ws = await client.ws_connect("/realtime", **options)
                _named("ServerEvent", STRICT).validate(await ws.receive_json(timeout=5))

                status = await _checked(await client.get("/status"), "/status", "get")
                assert [call["session"] for call in status["sessions"]] == ["s1"]
                for path in ("/session", mint):
                    busy = await client.post(path, headers=one)
                    assert busy.status == 409 and await _checked(busy, path, "post")
                path = "/realtime/{session_id}"
                other = await client.delete("/realtime/s1", headers=two)
                assert other.status == 403 and await _checked(other, path, "delete")
                ended = await client.delete("/realtime/s1", headers=one)
                assert ended.status == 200 and await _checked(ended, path, "delete")
                gone = await client.delete("/realtime/s1", headers=one)
                assert gone.status == 404 and await _checked(gone, path, "delete")

            await _checked(await client.get("/healthz"), "/healthz", "get")
            served = await client.get("/openapi.json")
            assert served.status == 200
            # The control-plane route serves the document's canonical bytes, which is
            # exactly what the site ships.
            from comfystream.openapi.canonical import document_bytes

            body = await served.read()
            assert body == document_bytes(DOCUMENT)
            assert json.loads(body) == DOCUMENT
            assert "turn-password" not in body.decode()

    asyncio.run(run())


def hearing(**settings):
    return {"audio": {"input": settings}}


def speaking(**settings):
    return {"audio": {"output": settings}}


def detecting(**settings):
    return hearing(turn_detection={"type": "server_vad", **settings})


def _limits():
    """Every numeric range the document gives for session settings, as (update, accepted)."""
    schemas = DOCUMENT["components"]["schemas"]
    for name, place in (
        ("SessionSettings", lambda **settings: settings),
        ("AudioOutputSettings", speaking),
        ("ServerVadSettings", detecting),
    ):
        for key, schema in schemas[name]["properties"].items():
            schema = schema["oneOf"][0] if "oneOf" in schema else schema
            if "minimum" not in schema:
                continue
            step = 1 if schema["type"] == "integer" else 0.01
            for value, accepted in (
                (schema["minimum"], True),
                (schema["maximum"], True),
                (schema["minimum"] - step, False),
                (schema["maximum"] + step, False),
            ):
                yield place(**{key: value}), accepted


TOOL = {"type": "function", "name": "get_weather"}
PCM = {"type": "audio/pcm", "rate": 24000}
LOGPROBS = "item.input_audio_transcription.logprobs"
SHARED = [
    ({}, True),
    ({"made_up": 1}, False),
    ({"instructions": "x" * protocol.MAX_INSTRUCTIONS_CHARS}, True),
    ({"instructions": "x" * (protocol.MAX_INSTRUCTIONS_CHARS + 1)}, False),
    *((speaking(voice=voice), True) for voice in VOICES),
    (speaking(voice="nope"), False),
    ({"voice": VOICES[0]}, False),
    (speaking(format=PCM), True),
    (speaking(format={"type": "audio/pcmu"}), True),
    (speaking(format={"type": "audio/pcm", "rate": 8000}), False),
    (speaking(format={"type": "audio/opus"}), False),
    (speaking(format="pcm16"), False),
    ({"output_modalities": ["text"]}, True),
    ({"output_modalities": []}, False),
    ({"output_modalities": ["audio", "text"]}, False),
    ({"output_modalities": ["video"]}, False),
    ({"tools": [TOOL] * protocol.MAX_TOOLS}, True),
    ({"tools": [TOOL] * (protocol.MAX_TOOLS + 1)}, False),
    ({"tools": [{"name": "bad name"}]}, False),
    ({"tools": [{**TOOL, "parameters": []}]}, False),
    ({"tools": [{"type": "mcp", "server_label": "x"}]}, False),
    *(({"tool_choice": choice}, True) for choice in protocol.TOOL_CHOICES),
    ({"tool_choice": {"type": "function", "name": "get_weather"}}, True),
    ({"tool_choice": "always"}, False),
    ({"max_output_tokens": "inf"}, True),
    ({"max_output_tokens": None}, False),
    ({"temperature": True}, False),
    ({"prompt": None}, True),
    ({"prompt": {"id": "pmpt_1"}}, False),
    ({"reasoning": {"effort": "low"}, "parallel_tool_calls": True}, True),
]
UPDATES = [
    *_limits(),
    *SHARED,
    ({"type": "realtime", "model": "gpt-realtime-2.1"}, True),
    ({"type": "transcription"}, False),
    ({"tracing": "auto", "truncation": "auto", "include": None}, True),
    ({"include": [LOGPROBS]}, False),
    (hearing(format=PCM, noise_reduction={"type": "far_field"}), True),
    (hearing(transcription=None), True),
    (hearing(transcription={"model": "gpt-4o-transcribe", "language": "en"}), True),
    (hearing(transcription={"language": "english"}), False),
    (hearing(turn_detection=None), True),
    (detecting(create_response=False, idle_timeout_ms=None), True),
    (detecting(idle_timeout_ms=5000), False),
    (detecting(interrupt_response="no"), False),
    (detecting(eagerness="low"), False),
    (hearing(turn_detection={"type": "semantic_vad", "eagerness": "low"}), True),
    (hearing(turn_detection={"type": "semantic_vad", "eagerness": "very"}), False),
    (hearing(turn_detection={"type": "semantic_vad", "threshold": 0.5}), False),
    (hearing(turn_detection={"type": "psychic"}), False),
    ({"conversation": "none"}, False),
]
REPLIES = [
    *SHARED,
    ({"type": "realtime"}, False),
    (hearing(format=PCM), False),
    ({"conversation": "none", "input": [], "metadata": {"topic": "x"}}, True),
    ({"input": [{"type": "item_reference", "id": "item_1"}]}, True),
    ({"conversation": "other"}, False),
    ({"metadata": None, "input": None}, True),
    ({"metadata": {"x": 1}}, False),
    ({"metadata": {"k" * (protocol.MAX_METADATA_KEY_CHARS + 1): "x"}}, False),
    ({"metadata": {str(n): "" for n in range(protocol.MAX_METADATA_PAIRS + 1)}}, False),
]


def _agrees(schema, read, raw, accepted):
    assert schema.is_valid(raw) is accepted
    if accepted:
        read(SessionConfig(), raw, VOICES)
    else:
        with pytest.raises(EventError):
            read(SessionConfig(), raw, VOICES)


@pytest.mark.parametrize(("update", "accepted"), UPDATES, ids=lambda value: str(value)[:70])
def test_settings_are_accepted_or_refused_as_documented(update, accepted):
    _agrees(SETTINGS, apply_session_update, update, accepted)


@pytest.mark.parametrize(("reply", "accepted"), REPLIES, ids=lambda value: str(value)[:70])
def test_reply_settings_are_accepted_or_refused_as_documented(reply, accepted):
    _agrees(REPLY, response_request, reply, accepted)


def test_published_copy_suits_every_runner():
    """Voices depend on the speech model a runner loaded, so the shared copy names none."""

    def voice(document):
        return document["components"]["schemas"]["AudioOutputSettings"]["properties"]["voice"]

    published = voice(voice_document())
    assert "enum" not in published and "/status" in published["description"]
    assert voice(DOCUMENT)["enum"] == VOICES
    assert f"{WIRE_RATE // 1000} kHz" in DOCUMENT["info"]["description"]
