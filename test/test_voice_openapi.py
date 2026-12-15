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
from comfystream.voice.agent import (
    EventError,
    RealtimeAgentSession,
    SessionConfig,
    apply_session_update,
)
from comfystream.voice.audio import WIRE_RATE, encode_pcm16
from comfystream.voice.engines import LlmDelta, ToolCall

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
        out["additionalProperties"] = False
    return out


def _validator(schema, document):
    return Draft202012Validator({**schema, "components": document["components"]})


def _named(name, document=DOCUMENT):
    return _validator({"$ref": f"#/components/schemas/{name}"}, document)


STRICT = {"components": _strict(DOCUMENT["components"])}
SETTINGS = _named("SessionSettings")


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
        call = _Call("websocket", transcripts=["by hand"], scripts=scripts)
        await call.say("count")
        await call.send("response.create")
        await settle(call.session)
        user, reply = (item["id"] for item in call.session.items)
        await call.send("conversation.item.retrieve", item_id=reply)
        await call.send("conversation.item.truncate", item_id=reply, audio_end_ms=100)
        await call.send("conversation.item.delete", item_id=user)
        await call.send("session.update", session={"turn_detection": None, "modalities": ["text"]})
        audio = encode_pcm16(np.zeros(WIRE_RATE, dtype=np.int16))
        await call.send("input_audio_buffer.append", audio=audio)
        await call.send("input_audio_buffer.clear")
        await call.send("input_audio_buffer.append", audio=audio)
        await call.send("input_audio_buffer.commit")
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

            bad = await client.post("/session", json={"speed": 9}, headers=one)
            assert (await _checked(bad, "/session", "post"))["error"]["param"] == "speed"
            minted = await client.post("/session", json={"voice": "echo"}, headers=one)
            session = await _checked(minted, "/session", "post")
            assert session["ice_servers"] == [turn]
            full = await client.post("/session", headers=two)
            assert full.status == 503 and await _checked(full, "/session", "post")

            for status, data, headers in (
                (415, "v=0", {"Content-Type": "text/plain"}),
                (401, "v=0", sdp),
                (413, "v" * (protocol.MAX_SDP_BYTES + 1), None),
                (400, "v=0", None),
            ):
                if headers is None:
                    fresh = await (await client.post("/session", headers=one)).json()
                    secret = fresh["client_secret"]["value"]
                    headers = {**sdp, "Authorization": f"Bearer {secret}"}
                refused = await client.post("/realtime", data=data, headers=headers)
                assert refused.status == status and await _checked(refused, "/realtime", "post")

            plain = await client.get("/realtime")
            assert plain.status == 426 and await _checked(plain, "/realtime", "get")

            # The secret goes where the document's security schemes say it can.
            schemes = DOCUMENT["components"]["securitySchemes"]
            for scheme in DOCUMENT["paths"]["/realtime"]["get"]["security"]:
                (name,) = scheme
                fresh = await (await client.post("/session", headers=one)).json()
                secret = fresh["client_secret"]["value"]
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
                busy = await client.post("/session", headers=one)
                assert busy.status == 409 and await _checked(busy, "/session", "post")
                path = "/realtime/{session_id}"
                other = await client.delete("/realtime/s1", headers=two)
                assert other.status == 403 and await _checked(other, path, "delete")
                ended = await client.delete("/realtime/s1", headers=one)
                assert ended.status == 200 and await _checked(ended, path, "delete")
                gone = await client.delete("/realtime/s1", headers=one)
                assert gone.status == 404 and await _checked(gone, path, "delete")

            await _checked(await client.get("/healthz"), "/healthz", "get")
            served = await client.get("/openapi.json")
            assert served.status == 200 and await served.json() == DOCUMENT
            assert "turn-password" not in await served.text()

    asyncio.run(run())


def _limits():
    """Every numeric range the document gives for session settings, as (update, accepted)."""
    schemas = DOCUMENT["components"]["schemas"]
    ranges = {
        ("turn_detection", key): schema
        for key, schema in schemas["TurnDetectionSettings"]["properties"].items()
    }
    for key, schema in schemas["SessionSettings"]["properties"].items():
        ranges[(key,)] = schema["oneOf"][0] if "oneOf" in schema else schema
    for path, schema in ranges.items():
        if "minimum" not in schema:
            continue
        step = 1 if schema["type"] == "integer" else 0.01
        for value, accepted in (
            (schema["minimum"], True),
            (schema["maximum"], True),
            (schema["minimum"] - step, False),
            (schema["maximum"] + step, False),
        ):
            update = value
            for key in reversed(path):
                update = {key: update}
            yield update, accepted


TOOL = {"type": "function", "name": "get_weather"}
UPDATES = [
    *_limits(),
    ({}, True),
    ({"model": "ignored", "made_up": 1}, True),
    ({"instructions": "x" * protocol.MAX_INSTRUCTIONS_CHARS}, True),
    ({"instructions": "x" * (protocol.MAX_INSTRUCTIONS_CHARS + 1)}, False),
    *(({"voice": voice}, True) for voice in VOICES),
    ({"voice": "nope"}, False),
    ({"modalities": ["text"]}, True),
    ({"modalities": []}, False),
    ({"modalities": ["video"]}, False),
    ({"input_audio_format": "pcm16", "output_audio_format": "pcm16"}, True),
    ({"input_audio_format": "g711_ulaw"}, False),
    ({"input_audio_transcription": None}, True),
    ({"input_audio_transcription": {"language": "en"}}, True),
    ({"input_audio_transcription": {"language": "english"}}, False),
    ({"turn_detection": None}, True),
    ({"turn_detection": {"type": "server_vad", "create_response": False}}, True),
    ({"turn_detection": {"type": "semantic_vad"}}, False),
    ({"turn_detection": {"interrupt_response": "no"}}, False),
    ({"tools": [TOOL] * protocol.MAX_TOOLS}, True),
    ({"tools": [TOOL] * (protocol.MAX_TOOLS + 1)}, False),
    ({"tools": [{"name": "bad name"}]}, False),
    ({"tools": [{**TOOL, "parameters": []}]}, False),
    ({"tools": [{"type": "web_search", "name": "search"}]}, False),
    *(({"tool_choice": choice}, True) for choice in protocol.TOOL_CHOICES),
    ({"tool_choice": {"type": "function", "name": "get_weather"}}, True),
    ({"tool_choice": "always"}, False),
    ({"max_response_output_tokens": "inf"}, True),
    ({"max_response_output_tokens": None}, True),
    ({"temperature": True}, False),
]


@pytest.mark.parametrize(("update", "accepted"), UPDATES, ids=lambda value: str(value)[:50])
def test_settings_are_accepted_or_refused_as_documented(update, accepted):
    assert SETTINGS.is_valid(update) is accepted
    if accepted:
        apply_session_update(SessionConfig(), update, VOICES)
    else:
        with pytest.raises(EventError):
            apply_session_update(SessionConfig(), update, VOICES)


def test_published_copy_suits_every_runner():
    """Voices depend on the speech model a runner loaded, so the shared copy names none."""
    published = voice_document()["components"]["schemas"]["SessionSettings"]["properties"]["voice"]
    assert "enum" not in published and "/status" in published["description"]
    assert (
        DOCUMENT["components"]["schemas"]["SessionSettings"]["properties"]["voice"]["enum"]
        == VOICES
    )
    assert f"{WIRE_RATE // 1000} kHz" in DOCUMENT["info"]["description"]
