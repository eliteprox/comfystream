"""Clients of OpenAI's retired beta keep working: ``POST /session`` calls speak its names."""

import asyncio
import json

import numpy as np
from test_voice_agent import FakeSTT, ScriptedLLM, make_session, settle, silence, tone, user_text

from comfystream.voice import beta
from comfystream.voice.engines import LlmDelta, ToolCall
from comfystream.voice.settings import EventError, SessionConfig, apply_session_update

VOICES = ["alloy", "echo"]


def beta_session(stt, llm, **options):
    """A call as a beta client sees it: what it sends is read, and what it gets was written."""
    session, _ = make_session(stt, llm, policy=beta.POLICY, **options)
    events = []

    def receive(event):
        if (said := beta.write_event(json.loads(json.dumps(event)))) is not None:
            events.append(said)

    async def send(event):
        await session.handle_event(beta.read_event(event))

    session._send = receive
    return session, events, send


def test_flat_settings_round_trip():
    flat = {
        "instructions": "Be brief.",
        "voice": "echo",
        "speed": 1.5,
        "modalities": ["text", "audio"],
        "input_audio_format": "g711_ulaw",
        "output_audio_format": "pcm16",
        "input_audio_transcription": {"model": "whisper-1", "language": "en"},
        "turn_detection": {"type": "server_vad", "silence_duration_ms": 900},
        "tool_choice": "none",
        "temperature": 0.6,
        "max_response_output_tokens": 100,
        "made_up": 1,
    }
    config = apply_session_update(SessionConfig(), beta.read_settings(flat), VOICES)
    written = beta.write_session(config.to_json(session_id="s1", stt_model="whisper"))
    assert written["modalities"] == ["audio", "text"]
    assert written["input_audio_transcription"] == {"model": "whisper", "language": "en"}
    assert written["turn_detection"]["silence_duration_ms"] == 900
    same = set(flat) - {"modalities", "input_audio_transcription", "turn_detection", "made_up"}
    assert {name: written[name] for name in same} == {name: flat[name] for name in same}

    later = {"max_response_output_tokens": None, "modalities": ["text"], "turn_detection": None}
    config = apply_session_update(config, beta.read_settings(later), VOICES)
    written = beta.write_session(config.to_json(session_id="s1", stt_model="whisper"))
    assert written["max_response_output_tokens"] == "inf" and written["modalities"] == ["text"]
    assert written["turn_detection"] is None and written["voice"] == "echo"


def test_refusals_name_the_beta_setting():
    for flat, param in (
        ({"voice": "nope"}, "voice"),
        ({"modalities": ["video"]}, "modalities"),
        ({"modalities": ["audio", "video"]}, "modalities"),
        ({"input_audio_format": "opus"}, "input_audio_format"),
        ({"turn_detection": {"type": "psychic"}}, "turn_detection.type"),
        ({"tools": [{"name": "bad name"}]}, "tools[0].name"),
        ({"temperature": 9}, "temperature"),
    ):
        try:
            apply_session_update(SessionConfig(), beta.read_settings(flat), VOICES)
        except EventError as error:
            assert beta.write_error(error).param == param
        else:
            raise AssertionError(f"{flat} was accepted")


def test_a_spoken_turn_with_a_tool_call_in_beta_names():
    async def run():
        call = ToolCall(call_id="call_1", name="get_weather", arguments="{}")
        llm = ScriptedLLM([[LlmDelta(tool_calls=[call])], [LlmDelta(text="It is sunny.")]])
        session, events, send = beta_session(FakeSTT(["weather"]), llm, transport="websocket")
        session.start()
        tools = [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}]
        await send({"type": "session.update", "session": {"tools": tools, "voice": "echo"}})
        session.feed_audio(np.concatenate([silence(0.3), tone(0.8), silence(0.7)]))
        await settle(session)
        output = {"type": "function_call_output", "call_id": "call_1", "output": "sunny"}
        await send({"type": "conversation.item.create", "item": output})
        await send({"type": "response.create"})
        await settle(session)

        names = [event["type"] for event in events]
        assert not [name for name in names if "output_audio" in name or "output_text" in name]
        assert not {"conversation.item.added", "conversation.item.done", "error"} & set(names)
        assert names.count("conversation.item.created") == 4
        for expected in (
            "response.audio.delta",
            "response.audio.done",
            "response.audio_transcript.delta",
            "response.audio_transcript.done",
            "response.function_call_arguments.done",
        ):
            assert expected in names
        assert events[1]["session"]["voice"] == "echo" and "audio" not in events[1]["session"]
        done = events[-1]["response"]
        assert done["modalities"] == ["audio", "text"] and done["voice"] == "echo"
        assert done["output"][0]["content"] == [{"type": "audio", "transcript": "It is sunny."}]
        assert session.items[-1]["content"][0]["type"] == "output_audio"  # unchanged inside

    asyncio.run(run())


def test_beta_turn_taking():
    """What the beta left to the runner: replies to a manual commit, and replacing a reply."""

    class Stalling:
        name = "stalling"

        async def stream(self, *args, **kwargs):
            yield LlmDelta(text="One. ")
            await asyncio.Event().wait()

    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Got it.")]])
        session, events, send = beta_session(FakeSTT(["manual turn"]), llm)
        await send({"type": "session.update", "session": {"turn_detection": None}})
        session.feed_audio(tone(1.0))
        await send({"type": "input_audio_buffer.commit"})
        await settle(session)
        assert events[-1]["type"] == "response.done"

        session, events, send = beta_session(FakeSTT([]), Stalling(), transport="websocket")
        await send({"type": "response.create"})
        await asyncio.sleep(0.05)
        await send({"type": "response.create", "response": {"modalities": ["text"]}})
        ended = [event["response"] for event in events if event["type"] == "response.done"]
        assert [response["status_details"]["reason"] for response in ended] == ["superseded"]
        # A reply cut short ends with `response.done` alone, as it always did here.
        assert "response.audio_transcript.done" not in [event["type"] for event in events]
        await session.close()

    asyncio.run(run())


def test_text_parts_of_any_role():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Hi.")]])
        session, events, send = beta_session(FakeSTT([]), llm)
        for role in ("system", "user", "assistant"):
            item = {"type": "message", "role": role, "content": [{"type": "text", "text": role}]}
            await send({"type": "conversation.item.create", "item": item})
        await send({"type": "conversation.item.create", "item": user_text("typed")})
        await send({"type": "response.create"})
        await settle(session)
        assert [m["content"] for m in llm.requests[0]["messages"][1:]] == [
            "system",
            "user",
            "assistant",
            "typed",
        ]
        assert events[2]["item"]["content"] == [{"type": "text", "text": "assistant"}]

    asyncio.run(run())


def test_malformed_events_reach_the_conversation():
    async def run():
        session, events, send = beta_session(FakeSTT([]), ScriptedLLM([]))
        for event in (
            [],
            {"type": 5},
            {"type": "session.update", "session": "x"},
            {"type": "response.create", "response": [1]},
            {"type": "conversation.item.create"},
            {"type": "conversation.item.create", "item": {"type": "message", "content": [1]}},
        ):
            await send(event)
        assert [event["type"] for event in events] == ["error"] * 6

    asyncio.run(run())
