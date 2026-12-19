import asyncio

import numpy as np
import pytest

from comfystream.voice.agent import (
    EventError,
    RealtimeAgentSession,
    SessionConfig,
    apply_session_update,
    chat_messages,
    split_sentences,
)
from comfystream.voice.engines import LlmDelta, ToolCall, resample_to_output
from comfystream.voice.vad import ServerVad, TurnDetection, window_level

RATE = 16000


def tone(seconds: float, amplitude: float = 0.3) -> np.ndarray:
    t = np.arange(int(RATE * seconds)) / RATE
    return (np.sin(2 * np.pi * 220 * t) * amplitude * 32767).astype(np.int16)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(RATE * seconds), dtype=np.int16)


class FakeSTT:
    name = "fake-whisper"

    def __init__(self, transcripts):
        self.transcripts = list(transcripts)
        self.calls = []

    async def transcribe(self, pcm16k, language=None):
        self.calls.append(pcm16k.size)
        return self.transcripts.pop(0) if self.transcripts else ""


class FakeTTS:
    name = "fake-tts"

    def __init__(self, delay: float = 0.0):
        self.spoken = []
        self.delay = delay

    def voices(self):
        return ["alloy", "echo"]

    async def synthesize(self, text, voice, speed=1.0):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.spoken.append((text, voice))
        return np.full(4800, 1000, dtype=np.int16)  # 100 ms at 48 kHz


class ScriptedLLM:
    """Each stream() call plays the next script: a list of LlmDelta."""

    name = "fake-llm"

    def __init__(self, scripts, delay: float = 0.0):
        self.scripts = list(scripts)
        self.requests = []
        self.delay = delay

    async def stream(self, messages, *, tools, tool_choice, temperature, max_tokens):
        self.requests.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        for delta in self.scripts.pop(0):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield delta


def make_session(stt, llm, tts=None, config=None):
    events = []
    session = RealtimeAgentSession(
        session_id="sess-1",
        config=config or SessionConfig(model="fake-llm"),
        stt=stt,
        llm=llm,
        tts=tts or FakeTTS(),
        send=events.append,
    )
    return session, events


def types(events):
    return [event["type"] for event in events]


async def settle(session):
    for _ in range(200):
        await asyncio.sleep(0.01)
        if session.response is None and not any(not t.done() for t in session._tasks):
            return


def test_vad_detects_turn_with_prefix_padding():
    vad = ServerVad(TurnDetection(silence_duration_ms=400, prefix_padding_ms=200))
    events = vad.feed(silence(0.5)) + vad.feed(tone(1.0)) + vad.feed(silence(0.6))
    assert [e.kind for e in events] == ["speech_started", "speech_stopped"]
    committed = events[1].audio
    # 200 ms prefix + 1 s speech + 400 ms trailing silence (20 ms windows).
    assert abs(committed.size / RATE - 1.6) < 0.05
    assert events[0].audio_ms == 500 - 200


def test_vad_ignores_clicks_and_quiet_noise():
    vad = ServerVad(TurnDetection())
    click = np.concatenate([tone(0.06), silence(0.5)])
    noise = (np.random.default_rng(0).normal(0, 30, RATE)).astype(np.int16)
    assert vad.feed(click) == []
    assert vad.feed(noise) == []
    assert window_level(silence(0.02)) == 0.0
    assert window_level(tone(0.02, amplitude=1.0)) > 0.9


def test_session_update_validates_and_maps_fields():
    config = apply_session_update(
        SessionConfig(),
        {
            "voice": "echo",
            "tools": [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}],
            "tool_choice": "auto",
            "turn_detection": {"type": "server_vad", "silence_duration_ms": 800},
            "max_response_output_tokens": "inf",
        },
        ["alloy", "echo"],
    )
    assert config.voice == "echo"
    assert config.tools[0]["name"] == "get_weather"
    assert config.turn_detection.silence_duration_ms == 800
    assert config.max_output_tokens is None
    assert apply_session_update(config, {"turn_detection": None}, []).turn_detection is None
    for bad in ({"voice": "nope"}, {"tools": [{"name": "bad name"}]}, {"temperature": 9}, {"modalities": ["video"]}):
        with pytest.raises(EventError):
            apply_session_update(SessionConfig(), bad, ["alloy"])


def test_chat_messages_merge_tool_calls_and_outputs():
    items = [
        {"id": "1", "type": "message", "role": "user", "content": [{"type": "input_audio", "transcript": "weather?"}]},
        {"id": "2", "type": "function_call", "call_id": "c1", "name": "get_weather", "arguments": '{"location":"Paris"}'},
        {"id": "3", "type": "function_call", "call_id": "c2", "name": "get_weather", "arguments": '{"location":"Rome"}'},
        {"id": "4", "type": "function_call_output", "call_id": "c1", "output": "20C"},
        {"id": "5", "type": "message", "role": "assistant", "content": [{"type": "audio", "transcript": "It is warm."}]},
    ]
    messages = chat_messages("sys", items)
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "assistant"]
    assert [c["id"] for c in messages[2]["tool_calls"]] == ["c1", "c2"]
    assert messages[3] == {"role": "tool", "tool_call_id": "c1", "content": "20C"}


def test_split_sentences_streams_speakable_chunks():
    chunks, rest = split_sentences("Hello there. How are", final=False)
    assert chunks == ["Hello there."] and rest == "How are"
    chunks, rest = split_sentences(rest + " you?", final=True)
    assert chunks == ["How are you?"] and rest == ""
    long = "word " * 60
    chunks, rest = split_sentences(long, final=False)
    assert chunks and len(chunks[0]) <= 160


def test_resample_to_output_rate():
    out = resample_to_output(np.zeros(24000, dtype=np.float32), 24000)
    assert out.dtype == np.int16
    assert abs(out.size - 48000) < 1200


def test_voice_turn_produces_transcript_and_spoken_response():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Hello! "), LlmDelta(text="How can I help?")]])
        tts = FakeTTS()
        session, events = make_session(FakeSTT(["hi there"]), llm, tts)
        session.start()
        session.feed_audio(silence(0.3))
        session.feed_audio(tone(0.8))
        session.feed_audio(silence(0.7))
        await settle(session)
        names = types(events)
        assert names[0] == "session.created"
        for expected in (
            "input_audio_buffer.speech_started",
            "input_audio_buffer.speech_stopped",
            "input_audio_buffer.committed",
            "conversation.item.input_audio_transcription.completed",
            "response.created",
            "response.audio_transcript.delta",
            "response.audio.done",
            "response.audio_transcript.done",
            "response.done",
        ):
            assert expected in names, expected
        done = [e for e in events if e["type"] == "response.done"][0]["response"]
        assert done["status"] == "completed"
        assert done["output"][0]["content"][0]["transcript"] == "Hello! How can I help?"
        assert [text for text, _ in tts.spoken] == ["Hello!", "How can I help?"]
        assert llm.requests[0]["messages"][-1] == {"role": "user", "content": "hi there"}
        assert session.track.queued_ms == 200

    asyncio.run(run())


def test_function_call_round_trip_like_reference_client():
    async def run():
        llm = ScriptedLLM(
            [
                [LlmDelta(tool_calls=[ToolCall(call_id="call_1", name="get_weather", arguments='{"location":"Antwerp"}')])],
                [LlmDelta(text="It is 12 degrees in Antwerp.")],
            ]
        )
        session, events = make_session(FakeSTT([]), llm)
        await session.handle_event(
            {"type": "session.update", "session": {"tools": [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}], "tool_choice": "auto"}}
        )
        await session.handle_event(
            {"type": "conversation.item.create", "previous_item_id": None, "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Weather in Antwerp?"}]}}
        )
        await session.handle_event({"type": "response.create"})
        await settle(session)
        done = [e for e in events if e["type"] == "response.done"][-1]["response"]
        call = done["output"][0]
        assert call["type"] == "function_call" and call["name"] == "get_weather" and call["call_id"] == "call_1"
        assert llm.requests[0]["tools"][0]["name"] == "get_weather"

        await session.handle_event(
            {"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": "call_1", "output": '{"temperature":12}'}}
        )
        await session.handle_event({"type": "response.create"})
        await settle(session)
        final = [e for e in events if e["type"] == "response.done"][-1]["response"]
        assert final["output"][0]["content"][0]["transcript"] == "It is 12 degrees in Antwerp."
        roles = [m["role"] for m in llm.requests[1]["messages"]]
        assert roles == ["system", "user", "assistant", "tool"]

    asyncio.run(run())


def test_barge_in_cancels_response_and_flushes_audio():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text=f"Sentence {i}. ") for i in range(50)]], delay=0.02)
        session, events = make_session(FakeSTT([]), llm)
        await session.handle_event(
            {"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "talk"}]}}
        )
        await session.handle_event({"type": "response.create"})
        await asyncio.sleep(0.2)
        assert session.response is not None
        session.feed_audio(tone(0.3))
        await settle(session)
        done = [e for e in events if e["type"] == "response.done"][0]["response"]
        assert done["status"] == "cancelled"
        assert done["status_details"]["reason"] == "turn_detected"
        assert "output_audio_buffer.cleared" in types(events)
        assert session.track.queued_ms == 0
        assert session.stats["interruptions"] == 1

    asyncio.run(run())


def test_manual_commit_without_turn_detection():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Got it.")]])
        stt = FakeSTT(["manual turn"])
        session, events = make_session(stt, llm)
        await session.handle_event({"type": "session.update", "session": {"turn_detection": None}})
        session.feed_audio(tone(2.0))
        assert "input_audio_buffer.speech_started" not in types(events)
        await session.handle_event({"type": "input_audio_buffer.commit"})
        await settle(session)
        assert stt.calls == [32000]
        assert "response.done" in types(events)

    asyncio.run(run())


def test_text_only_modality_and_errors():
    async def run():
        tts = FakeTTS()
        session, events = make_session(FakeSTT([]), ScriptedLLM([[LlmDelta(text="plain text")]]), tts)
        await session.handle_event({"type": "response.create", "response": {"modalities": ["text"]}})
        await settle(session)
        assert "response.text.done" in types(events) and tts.spoken == []
        await session.handle_event({"type": "response.cancel", "event_id": "evt_c"})
        await session.handle_event({"type": "bogus"})
        await session.handle_event({"type": "input_audio_buffer.commit"})
        errors = [e["error"] for e in events if e["type"] == "error"]
        assert [e["code"] for e in errors] == ["response_cancel_not_active", "invalid_event", "input_audio_buffer_commit_empty"]
        assert errors[0]["event_id"] == "evt_c"

    asyncio.run(run())


def test_llm_failure_reports_failed_response():
    class BrokenLLM:
        name = "broken"

        async def stream(self, *args, **kwargs):
            raise RuntimeError("LLM returned HTTP 500")
            yield  # pragma: no cover

    async def run():
        session, events = make_session(FakeSTT([]), BrokenLLM())
        await session.handle_event({"type": "response.create"})
        await settle(session)
        done = [e for e in events if e["type"] == "response.done"][0]["response"]
        assert done["status"] == "failed"
        assert any(e["type"] == "error" and e["error"]["code"] == "generation_failed" for e in events)

    asyncio.run(run())
