import asyncio
import base64

import numpy as np
import pytest

from comfystream.voice.agent import (
    EventError,
    RealtimeAgentSession,
    SessionConfig,
    apply_session_update,
    chat_messages,
    heard_prefix,
    split_sentences,
)
from comfystream.voice.audio import PlaybackClock, decode_pcm16, encode_pcm16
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


def make_session(stt, llm, tts=None, config=None, transport="webrtc"):
    events = []
    session = RealtimeAgentSession(
        session_id="sess-1",
        config=config or SessionConfig(model="fake-llm"),
        stt=stt,
        llm=llm,
        tts=tts or FakeTTS(),
        send=events.append,
        transport=transport,
    )
    return session, events


WIRE_RATE = 24000


def wire_turn() -> np.ndarray:
    """One spoken turn as a WebSocket caller sends it: 24 kHz PCM16."""
    t = np.arange(int(WIRE_RATE * 0.8)) / WIRE_RATE
    speech = (np.sin(2 * np.pi * 220 * t) * 0.3 * 32767).astype(np.int16)
    quiet = np.zeros(int(WIRE_RATE * 0.3), dtype=np.int16)
    return np.concatenate([quiet, speech, np.zeros(WIRE_RATE, dtype=np.int16)])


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


def test_websocket_append_turn_streams_audio_deltas():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Hello there. How are you?")]])
        stt = FakeSTT(["hi over the socket"])
        session, events = make_session(stt, llm, transport="websocket")
        session.start()
        audio = wire_turn()
        for start in range(0, audio.size, 480):  # 20 ms appends, as callers send them
            await session.handle_event({"type": "input_audio_buffer.append", "audio": encode_pcm16(audio[start : start + 480])})
        await settle(session)
        names = types(events)
        assert "input_audio_buffer.speech_started" in names and "input_audio_buffer.committed" in names
        # 2.1 s at 24 kHz in, resampled to 16 kHz; the VAD trims trailing silence.
        assert len(stt.calls) == 1 and 12000 < stt.calls[0] < 33600
        done = [e for e in events if e["type"] == "response.done"][0]["response"]
        assert done["status"] == "completed"
        message = done["output"][0]
        deltas = [e for e in events if e["type"] == "response.audio.delta"]
        assert len(deltas) == 2  # one 100 ms TTS chunk per sentence
        assert {d["item_id"] for d in deltas} == {message["id"]}
        assert {d["response_id"] for d in deltas} == {done["id"]}
        samples = np.concatenate([decode_pcm16(d["delta"]) for d in deltas])
        assert abs(samples.size - 4800) <= 32  # 200 ms at 24 kHz
        assert np.abs(samples).max() > 500
        assert names.index("response.audio.delta") < names.index("response.audio.done")
        assert not any(name.startswith("output_audio_buffer.") for name in names)
        assert session.describe()["transport"] == "websocket"

    asyncio.run(run())


def test_websocket_rejects_bad_audio_and_webrtc_only_events():
    async def run():
        session, events = make_session(FakeSTT([]), ScriptedLLM([]), transport="websocket")
        await session.handle_event({"type": "input_audio_buffer.append", "audio": "not base64!"})
        await session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(b"\x01\x02\x03").decode()})
        await session.handle_event({"type": "input_audio_buffer.append"})
        await session.handle_event({"type": "output_audio_buffer.clear"})
        await session.handle_event({"type": "session.update", "session": {"input_audio_format": "g711_ulaw"}})
        errors = [e["error"] for e in events if e["type"] == "error"]
        assert [(e["code"], e["param"]) for e in errors] == [
            ("invalid_value", "audio"),
            ("invalid_value", "audio"),
            ("invalid_value", "audio"),
            ("unsupported", None),
            ("invalid_value", "input_audio_format"),
        ]
        with pytest.raises(AttributeError):
            session.track

        webrtc, webrtc_events = make_session(FakeSTT([]), ScriptedLLM([]))
        await webrtc.handle_event({"type": "input_audio_buffer.append", "audio": encode_pcm16(np.zeros(480, dtype=np.int16))})
        assert [e["error"]["code"] for e in webrtc_events if e["type"] == "error"] == ["unsupported"]
        with pytest.raises(ValueError):
            make_session(FakeSTT([]), ScriptedLLM([]), transport="carrier-pigeon")

    asyncio.run(run())


def test_truncate_cuts_transcript_to_heard_audio():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="One two three. Four five six.")], [LlmDelta(text="Sure.")]])
        session, events = make_session(FakeSTT([]), llm, transport="websocket")
        await session.handle_event(
            {"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "count"}]}}
        )
        await session.handle_event({"type": "response.create"})
        await settle(session)
        user, reply = session.items
        # A playhead a little past the 200 ms sent (rounding) means "heard it all".
        await session.handle_event({"type": "conversation.item.truncate", "item_id": reply["id"], "content_index": 0, "audio_end_ms": 215})
        assert reply["content"][0]["transcript"] == "One two three. Four five six."
        # The caller heard the first 100 ms.
        await session.handle_event({"type": "conversation.item.truncate", "item_id": reply["id"], "content_index": 0, "audio_end_ms": 100})
        assert reply["content"][0]["transcript"] == "One two three."
        truncated = [e for e in events if e["type"] == "conversation.item.truncated"]
        assert [e["audio_end_ms"] for e in truncated] == [200, 100]
        assert truncated[1]["item_id"] == reply["id"]

        await session.handle_event({"type": "conversation.item.truncate", "item_id": reply["id"], "audio_end_ms": 400})
        await session.handle_event({"type": "conversation.item.truncate", "item_id": user["id"], "audio_end_ms": 0})
        await session.handle_event({"type": "conversation.item.truncate", "item_id": reply["id"], "audio_end_ms": -1})
        errors = [e["error"] for e in events if e["type"] == "error"]
        assert [(e["code"], e["param"]) for e in errors] == [
            ("invalid_value", "audio_end_ms"),
            ("invalid_value", "item_id"),
            ("invalid_value", "audio_end_ms"),
        ]

        await session.handle_event({"type": "response.create"})
        await settle(session)
        assert llm.requests[1]["messages"][-1] == {"role": "assistant", "content": "One two three."}

    asyncio.run(run())


def test_heard_prefix_and_playback_clock():
    assert heard_prefix("One. Two.", 0.5) == "One."
    assert heard_prefix("One. Two.", 1.0) == "One. Two."
    assert heard_prefix("One. Two.", 0.0) == ""
    assert heard_prefix("abcdef ghi", 0.3) == ""
    assert heard_prefix("one two three four", 0.6) == "one two"

    now = [100.0]
    clock = PlaybackClock(clock=lambda: now[0])
    clock.push(np.zeros(48000, dtype=np.int16))  # 1 s of speech sent
    assert clock.playing and clock.queued_ms == 1000
    now[0] += 0.4
    clock.push(np.zeros(24000, dtype=np.int16))  # queued behind the first second
    assert clock.queued_ms == 1100
    now[0] += 1.2
    assert not clock.playing
    clock.push(np.zeros(4800, dtype=np.int16))
    assert clock.clear() and not clock.playing


class GatedTTS(FakeTTS):
    """Synthesis waits on a gate the test opens, to line up the barge-in race."""

    def __init__(self):
        super().__init__()
        self.gate = asyncio.Event()
        self.waiting = asyncio.Event()

    async def synthesize(self, text, voice, speed=1.0):
        self.waiting.set()
        await self.gate.wait()
        return await super().synthesize(text, voice, speed)


class StallingLLM:
    """Streams its text, then stays mid-generation until cancelled."""

    name = "stalling-llm"

    def __init__(self, texts):
        self.texts = texts
        self.stalled = asyncio.Event()

    async def stream(self, messages, *, tools, tool_choice, temperature, max_tokens):
        for text in self.texts:
            yield LlmDelta(text=text)
        self.stalled.set()
        await asyncio.Event().wait()


@pytest.mark.parametrize("transport", ["webrtc", "websocket"])
def test_cancel_drops_speech_that_finishes_synthesizing_after_it(transport):
    async def run():
        # Three sentences wait behind the gated TTS while the LLM is still
        # "generating". Opening the gate in the same step as the cancel queues
        # the speaker's wake-up ahead of its cancellation: the old race.
        llm = StallingLLM(["One. ", "Two. ", "Three. "])
        tts = GatedTTS()
        session, events = make_session(FakeSTT([]), llm, tts, transport=transport)
        await session.handle_event({"type": "response.create"})
        await asyncio.wait_for(llm.stalled.wait(), 5)
        await asyncio.wait_for(tts.waiting.wait(), 5)
        cut = len(events)
        tts.gate.set()
        await session.handle_event({"type": "response.cancel"})
        await settle(session)
        assert [e["response"]["status"] for e in events if e["type"] == "response.done"] == ["cancelled"]
        assert "response.audio.delta" not in types(events[cut:])
        assert session.output.queued_ms == 0
        assert all(not spoken for spoken in session._spoken.values())

    asyncio.run(run())


def test_truncate_ignores_text_the_llm_streamed_ahead_of_tts():
    async def run():
        sentences = ["Alpha alpha.", "Bravo bravo bravo bravo.", "Charlie charlie.", "Delta delta.", "Echo echo.", "Foxtrot."]
        llm = ScriptedLLM([[LlmDelta(text=s + " ") for s in sentences], [LlmDelta(text="Okay.")]])
        tts = FakeTTS(delay=0.05)  # 100 ms of audio per sentence, slower than the LLM
        session, events = make_session(FakeSTT([]), llm, tts, transport="websocket")
        await session.handle_event({"type": "response.create"})
        for _ in range(200):
            if len(tts.spoken) >= 2:
                break
            await asyncio.sleep(0.01)
        await session.handle_event({"type": "response.cancel"})
        await settle(session)
        reply = session.items[-1]
        assert reply["content"][0]["transcript"].rstrip().endswith("Foxtrot.")  # the LLM finished; TTS didn't

        # The caller heard sentence 1 and half of sentence 2.
        await session.handle_event({"type": "conversation.item.truncate", "item_id": reply["id"], "content_index": 0, "audio_end_ms": 150})
        assert reply["content"][0]["transcript"] == "Alpha alpha. Bravo bravo"
        await session.handle_event({"type": "response.create"})
        await settle(session)
        assert llm.requests[1]["messages"][-1] == {"role": "assistant", "content": "Alpha alpha. Bravo bravo"}
        assert not [e for e in events if e["type"] == "error"]

    asyncio.run(run())
