"""OpenAI's own client, unchanged, holds a conversation with the runner.

The SDK's types are the reference for the current Realtime API: every event the runner sends
must validate against them. (The SDK itself doesn't: it builds events without checking.)
"""

import asyncio
import base64
import json

import numpy as np
import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_voice_agent import FakeSTT, FakeTTS, ScriptedLLM, wire_turn

from comfystream.server.voice_runner import Engines, RunnerSettings, build_app
from comfystream.voice.engines import LlmDelta, ToolCall
from comfystream.voice.settings import SessionConfig

openai = pytest.importorskip("openai", minversion="2")
pytest.importorskip("websockets")
pydantic = pytest.importorskip("pydantic")

from openai.types.realtime import (  # noqa: E402
    ClientSecretCreateResponse,
    RealtimeServerEvent,
)

TOOL = {
    "type": "function",
    "name": "get_weather",
    "description": "The weather in a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
}


class GuideTTS(FakeTTS):
    def voices(self):
        return ["alloy", "marin"]


class Conversation:
    """The SDK's connection, checking each event it receives."""

    def __init__(self, connection):
        self.connection = connection
        self.events = []
        self._schema = pydantic.TypeAdapter(RealtimeServerEvent)

    async def until(self, kind):
        while True:
            raw = await asyncio.wait_for(self.connection.recv_bytes(), 10)
            event = json.loads(raw)
            self._schema.validate_python(event)
            self.events.append(event)
            assert event["type"] != "error" or kind == "error", event
            if event["type"] == kind:
                return self.connection.parse_event(raw)


def test_the_guides_conversation():
    async def run():
        usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
        call = ToolCall(call_id="call_1", name="get_weather", arguments='{"city":"Antwerp"}')
        llm = ScriptedLLM(
            [
                [LlmDelta(tool_calls=[call])],
                [LlmDelta(text="It is sunny. "), LlmDelta(text="Enjoy."), LlmDelta(usage=usage)],
                [LlmDelta(text="support")],
            ]
        )
        stt = FakeSTT(["what is the weather in antwerp"])
        engines = Engines(stt=stt, llm=llm, tts=GuideTTS())
        app = build_app(engines, RunnerSettings(defaults=SessionConfig(model="fake-llm")))
        async with TestClient(TestServer(app)) as http:
            base_url = str(http.make_url("/"))
            # A runner needs no key to set up a call; the secret it gives is the call's key.
            async with openai.AsyncOpenAI(api_key="unused", base_url=base_url) as setup:
                minted = await setup.realtime.client_secrets.create(session={"type": "realtime"})
            ClientSecretCreateResponse.model_validate(minted.model_dump())
            client = openai.AsyncOpenAI(api_key=minted.value, base_url=base_url)
            async with client.realtime.connect(model="gpt-realtime-2.1") as connection:
                talk = Conversation(connection)
                created = await talk.until("session.created")
                assert created.session.type == "realtime"
                await connection.session.update(
                    session={
                        "type": "realtime",
                        "model": "gpt-realtime-2.1",
                        "output_modalities": ["audio"],
                        "audio": {
                            "input": {
                                "format": {"type": "audio/pcm", "rate": 24000},
                                "turn_detection": {"type": "semantic_vad"},
                            },
                            "output": {"format": {"type": "audio/pcmu"}, "voice": "marin"},
                        },
                        "instructions": "Speak clearly and briefly.",
                        "tools": [TOOL],
                        "tool_choice": "auto",
                    }
                )
                updated = await talk.until("session.updated")
                assert updated.session.audio.output.voice == "marin"
                assert updated.session.audio.input.turn_detection.type == "semantic_vad"

                speech = wire_turn().astype("<i2").tobytes()
                for start in range(0, len(speech), 9600):
                    audio = base64.b64encode(speech[start : start + 9600]).decode()
                    await connection.input_audio_buffer.append(audio=audio)
                done = await talk.until("response.done")
                (asked,) = done.response.output
                assert asked.type == "function_call" and json.loads(asked.arguments)["city"]

                await connection.conversation.item.create(
                    item={
                        "type": "function_call_output",
                        "call_id": asked.call_id,
                        "output": "sunny",
                    }
                )
                await connection.response.create()
                done = await talk.until("response.done")
                assert done.response.status == "completed" and done.response.usage.total_tokens == 7
                (reply,) = done.response.output
                assert reply.content[0].type == "output_audio"
                assert reply.content[0].transcript == "It is sunny. Enjoy."
                spoken = b"".join(
                    base64.b64decode(event["delta"])
                    for event in talk.events
                    if event["type"] == "response.output_audio.delta"
                )
                assert abs(len(spoken) - 1600) <= 32  # two sentences, 200 ms of G.711

                await connection.response.create(
                    response={
                        "conversation": "none",
                        "metadata": {"topic": "classification"},
                        "output_modalities": ["text"],
                        "instructions": "Which team should answer?",
                    }
                )
                done = await talk.until("response.done")
                assert done.response.metadata == {"topic": "classification"}
                assert done.response.output[0].content[0].text == "support"

                await connection.conversation.item.truncate(
                    item_id=reply.id, content_index=0, audio_end_ms=100
                )
                await talk.until("conversation.item.truncated")
                await connection.conversation.item.retrieve(item_id=reply.id)
                await talk.until("conversation.item.retrieved")
                await connection.input_audio_buffer.clear()
                await talk.until("input_audio_buffer.cleared")
                await connection.conversation.item.delete(item_id=reply.id)
                await talk.until("conversation.item.deleted")

                await connection.send({"type": "scooby.dooby.doo", "event_id": "mine"})
                error = (await talk.until("error")).error
                assert error.type == "invalid_request_error" and error.event_id == "mine"
                assert error.code == "invalid_value" and error.param == "type"

                # Push-to-talk, as the guide does it.
                off = {"input": {"turn_detection": None}}
                await connection.session.update(session={"type": "realtime", "audio": off})
                await talk.until("session.updated")
                stt.transcripts.append("by hand")
                llm.scripts.append([LlmDelta(text="Heard you.")])
                second = base64.b64encode(np.zeros(24000, dtype="<i2").tobytes()).decode()
                await connection.input_audio_buffer.append(audio=second)
                await connection.input_audio_buffer.commit()
                await connection.response.create()
                await talk.until("response.done")
                assert llm.requests[-1]["messages"][-1]["content"] == "by hand"
            await client.close()

    asyncio.run(run())
