import asyncio
import base64

import numpy as np
import pytest

from comfystream.voice.agent import (
    RealtimeAgentSession,
    chat_messages,
    heard_prefix,
    split_sentences,
)
from comfystream.voice.audio import PlaybackClock, decode_audio, encode_audio
from comfystream.voice.engines import LlmDelta, ToolCall, resample_to_output
from comfystream.voice.settings import (
    EventError,
    SessionConfig,
    apply_session_update,
    response_request,
)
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


def make_session(stt, llm, tts=None, config=None, transport="webrtc", **options):
    events = []
    session = RealtimeAgentSession(
        session_id="sess-1",
        config=config or SessionConfig(model="fake-llm"),
        stt=stt,
        llm=llm,
        tts=tts or FakeTTS(),
        send=events.append,
        transport=transport,
        **options,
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


VOICES = ["alloy", "echo"]


def test_session_update_changes_only_what_it_names():
    config = apply_session_update(
        SessionConfig(),
        {
            "type": "realtime",
            "model": "gpt-realtime-2.1",
            "output_modalities": ["text"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcmu"},
                    "transcription": {"model": "gpt-4o-transcribe", "language": "nl"},
                    "turn_detection": {"type": "server_vad", "silence_duration_ms": 800},
                },
                "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "echo"},
            },
            "tools": [{"type": "function", "name": "get_weather", "parameters": {"type": "object"}}],
            "tool_choice": "required",
            "max_output_tokens": 50,
        },
        VOICES,
    )
    later = apply_session_update(
        config,
        {
            "audio": {"input": {"turn_detection": {"type": "server_vad", "threshold": 0.7}}},
            "max_output_tokens": "inf",
        },
        VOICES,
    )
    body = later.to_json(session_id="s", stt_model="whisper")
    assert body["audio"] == {
        "input": {
            "format": {"type": "audio/pcmu"},
            "noise_reduction": None,
            "transcription": {"model": "whisper", "language": "nl"},
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.7,
                "prefix_padding_ms": 300,
                "silence_duration_ms": 800,
                "create_response": True,
                "interrupt_response": True,
            },
        },
        "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "echo", "speed": 1.0},
    }
    assert body["output_modalities"] == ["text"] and body["tool_choice"] == "required"
    assert body["tools"][0]["name"] == "get_weather" and body["max_output_tokens"] == "inf"
    off = apply_session_update(later, {"audio": {"input": {"turn_detection": None}}}, VOICES)
    assert off.turn_detection is None


def test_semantic_vad_is_a_silence_that_suits_its_eagerness():
    def detection(raw, config=SessionConfig()):
        update = {"audio": {"input": {"turn_detection": raw}}}
        return apply_session_update(config, update, VOICES)

    low = detection({"type": "semantic_vad", "eagerness": "low", "interrupt_response": False})
    high = detection({"type": "semantic_vad", "eagerness": "high"}, low)
    assert low.turn_detection.silence_duration_ms > high.turn_detection.silence_duration_ms
    assert high.turn_detection.to_json() == {
        "type": "semantic_vad",
        "eagerness": "high",
        "create_response": True,
        "interrupt_response": False,
    }
    assert detection({"type": "semantic_vad"}).turn_detection.to_json()["eagerness"] == "auto"
    assert detection({"type": "server_vad"}, high).turn_detection == TurnDetection()


@pytest.mark.parametrize(
    ("update", "param"),
    [
        ({"voice": "echo"}, "session.voice"),  # the beta's flat name
        ({"type": "transcription"}, "session.type"),
        ({"output_modalities": ["audio", "text"]}, "session.output_modalities"),
        ({"prompt": {"id": "pmpt_1"}}, "session.prompt"),
        ({"include": ["item.input_audio_transcription.logprobs"]}, "session.include"),
        ({"tools": [{"type": "mcp", "server_label": "x"}]}, "session.tools[0]"),
        ({"audio": {"output": {"voice": "nope"}}}, "session.audio.output.voice"),
        (
            {"audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000}}}},
            "session.audio.input.format.rate",
        ),
        (
            {"audio": {"input": {"turn_detection": {"type": "server_vad", "idle_timeout_ms": 5000}}}},
            "session.audio.input.turn_detection.idle_timeout_ms",
        ),
        (None, "session"),
    ],
)
def test_settings_it_cannot_serve_are_refused_by_path(update, param):
    with pytest.raises(EventError) as refused:
        apply_session_update(SessionConfig(), update, VOICES)
    assert refused.value.param == param


def test_settings_that_only_tune_are_accepted_and_reported_as_off():
    config = apply_session_update(
        SessionConfig(),
        {
            "tracing": "auto",
            "truncation": {"type": "retention_ratio", "retention_ratio": 0.8},
            "parallel_tool_calls": False,
            "reasoning": {"effort": "low"},
            "audio": {"input": {"noise_reduction": {"type": "near_field"}}},
        },
        VOICES,
    )
    assert config == SessionConfig()
    body = config.to_json(session_id="s", stt_model="whisper")
    assert body["tracing"] is None and body["truncation"] == "disabled"
    assert body["audio"]["input"]["noise_reduction"] is None


def test_a_single_reply_has_its_own_settings():
    request = response_request(
        SessionConfig(voice="alloy"),
        {
            "conversation": "none",
            "input": [],
            "metadata": {"topic": "pizza"},
            "audio": {"output": {"voice": "echo", "format": {"type": "audio/pcma"}}},
        },
        VOICES,
    )
    assert request.config.voice == "echo" and request.config.output_format == "audio/pcma"
    assert not request.in_conversation and request.input == ()
    assert response_request(SessionConfig(), None, VOICES).in_conversation
    for bad, param in (
        ({"audio": {"input": {}}}, "response.audio.input"),
        ({"conversation": "other"}, "response.conversation"),
        ({"metadata": {"n": 1}}, "response.metadata"),
        ({"input": "hi"}, "response.input"),
        ({"type": "realtime"}, "response.type"),
    ):
        with pytest.raises(EventError) as refused:
            response_request(SessionConfig(), bad, VOICES)
        assert refused.value.param == param


def test_chat_messages_merge_tool_calls_and_outputs():
    items = [
        {"id": "1", "type": "message", "role": "user", "content": [{"type": "input_audio", "transcript": "weather?"}]},
        {"id": "2", "type": "function_call", "call_id": "c1", "name": "get_weather", "arguments": '{"location":"Paris"}'},
        {"id": "3", "type": "function_call", "call_id": "c2", "name": "get_weather", "arguments": '{"location":"Rome"}'},
        {"id": "4", "type": "function_call_output", "call_id": "c1", "output": "20C"},
        {"id": "5", "type": "message", "role": "assistant", "content": [{"type": "output_audio", "transcript": "It is warm."}]},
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
            "response.output_audio_transcript.delta",
            "response.output_audio.done",
            "response.output_audio_transcript.done",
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
        await session.handle_event({"type": "session.update", "session": {"audio": {"input": {"turn_detection": None}}}})
        session.feed_audio(tone(2.0))
        assert "input_audio_buffer.speech_started" not in types(events)
        await session.handle_event({"type": "input_audio_buffer.commit"})
        await settle(session)
        assert stt.calls == [32000] and "response.created" not in types(events)
        # As the guide's push-to-talk does: commit, then ask, without waiting for the transcript.
        session.feed_audio(tone(1.0))
        stt.transcripts.append("second turn")
        await session.handle_event({"type": "input_audio_buffer.commit"})
        await session.handle_event({"type": "response.create"})
        await settle(session)
        assert "response.done" in types(events)
        assert llm.requests[0]["messages"][1:] == [
            {"role": "user", "content": "manual turn"},
            {"role": "user", "content": "second turn"},
        ]

    asyncio.run(run())


def test_text_only_modality_and_errors():
    async def run():
        tts = FakeTTS()
        session, events = make_session(FakeSTT([]), ScriptedLLM([[LlmDelta(text="plain text")]]), tts)
        await session.handle_event({"type": "response.create", "response": {"output_modalities": ["text"]}})
        await settle(session)
        assert "response.output_text.done" in types(events) and tts.spoken == []
        await session.handle_event({"type": "response.cancel", "event_id": "evt_c"})
        await session.handle_event({"type": "bogus"})
        await session.handle_event({"type": "input_audio_buffer.commit"})
        errors = [e["error"] for e in events if e["type"] == "error"]
        assert [e["code"] for e in errors] == ["response_cancel_not_active", "invalid_value", "input_audio_buffer_commit_empty"]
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
            await session.handle_event({"type": "input_audio_buffer.append", "audio": encode_audio(audio[start : start + 480])})
        await settle(session)
        names = types(events)
        assert "input_audio_buffer.speech_started" in names and "input_audio_buffer.committed" in names
        # 2.1 s at 24 kHz in, resampled to 16 kHz; the VAD trims trailing silence.
        assert len(stt.calls) == 1 and 12000 < stt.calls[0] < 33600
        done = [e for e in events if e["type"] == "response.done"][0]["response"]
        assert done["status"] == "completed"
        message = done["output"][0]
        deltas = [e for e in events if e["type"] == "response.output_audio.delta"]
        assert len(deltas) == 2  # one 100 ms TTS chunk per sentence
        assert {d["item_id"] for d in deltas} == {message["id"]}
        assert {d["response_id"] for d in deltas} == {done["id"]}
        samples = np.concatenate([decode_audio(d["delta"]) for d in deltas])
        assert abs(samples.size - 4800) <= 32  # 200 ms at 24 kHz
        assert np.abs(samples).max() > 500
        assert names.index("response.output_audio.delta") < names.index("response.output_audio.done")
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
        await session.handle_event({"type": "session.update", "session": {"audio": {"input": {"format": {"type": "audio/opus"}}}}})
        errors = [e["error"] for e in events if e["type"] == "error"]
        assert [(e["code"], e["param"]) for e in errors] == [
            ("invalid_value", "audio"),
            ("invalid_value", "audio"),
            ("invalid_value", "audio"),
            ("unsupported", None),
            ("invalid_value", "session.audio.input.format.type"),
        ]
        with pytest.raises(AttributeError):
            session.track

        webrtc, webrtc_events = make_session(FakeSTT([]), ScriptedLLM([]))
        await webrtc.handle_event({"type": "input_audio_buffer.append", "audio": encode_audio(np.zeros(480, dtype=np.int16))})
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
        assert "response.output_audio.delta" not in types(events[cut:])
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


def user_text(text, **fields):
    content = [{"type": "input_text", "text": text}]
    return {"type": "message", "role": "user", "content": content, **fields}


def test_a_turn_is_one_item_from_speech_to_transcript():
    async def run():
        session, events = make_session(FakeSTT(["hi"]), ScriptedLLM([[LlmDelta(text="Hello.")]]))
        session.feed_audio(np.concatenate([silence(0.3), tone(0.8), silence(0.7)]))
        await settle(session)
        item = session.items[0]["id"]
        about = [e for e in events if e.get("item_id") == item or e.get("item", {}).get("id") == item]
        assert types(about) == [
            "input_audio_buffer.speech_started",
            "input_audio_buffer.speech_stopped",
            "input_audio_buffer.committed",
            "conversation.item.added",
            "conversation.item.done",
            "conversation.item.input_audio_transcription.completed",
        ]
        assert about[-1]["usage"]["type"] == "duration" and about[-1]["usage"]["seconds"] > 0.8

    asyncio.run(run())


def test_a_reply_cut_short_still_closes_what_it_opened():
    async def run():
        llm = StallingLLM(["One. ", "Two. "])
        session, events = make_session(FakeSTT([]), llm, transport="websocket")
        await session.handle_event({"type": "response.create"})
        await asyncio.wait_for(llm.stalled.wait(), 5)
        await session.handle_event({"type": "response.cancel", "response_id": session.response.response_id})
        assert types(events)[-6:] == [
            "response.output_audio.done",
            "response.output_audio_transcript.done",
            "response.content_part.done",
            "conversation.item.done",
            "response.output_item.done",
            "response.done",
        ]
        assert events[-2]["item"]["status"] == "incomplete"
        assert events[-1]["response"]["status_details"]["reason"] == "client_cancelled"

    asyncio.run(run())


def test_a_reply_cancelled_before_it_starts_still_ends():
    async def run():
        session, events = make_session(FakeSTT([]), StallingLLM([]))
        await session.handle_event({"type": "response.create"})
        await session.handle_event({"type": "response.cancel"})
        assert types(events) == ["response.created", "response.done"]
        assert events[-1]["response"]["status"] == "cancelled" and session.response is None

    asyncio.run(run())


def test_the_conversation_has_one_reply_at_a_time():
    async def run():
        llm = StallingLLM(["One. "])
        session, events = make_session(FakeSTT(["wait"]), llm)
        await session.handle_event({"type": "response.create"})
        await asyncio.wait_for(llm.stalled.wait(), 5)
        first = session.response.response_id
        await session.handle_event({"type": "response.create", "event_id": "again"})
        error = events[-1]["error"]
        assert error["code"] == "conversation_already_has_active_response"
        assert error["event_id"] == "again" and session.response.response_id == first

        # Words spoken over it replace it, even when its start raced their transcription.
        session.feed_audio(np.concatenate([tone(0.8), silence(0.7)]))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if session.response is not None and session.response.response_id != first:
                break
        assert session.response.response_id != first
        await session.close()

    asyncio.run(run())


def test_speech_is_not_answered_over_a_reply_it_may_not_interrupt():
    async def run():
        llm = StallingLLM(["One. "])
        session, events = make_session(FakeSTT(["wait"]), llm, transport="websocket")
        detection = {"type": "server_vad", "interrupt_response": False}
        await session.handle_event(
            {"type": "session.update", "session": {"audio": {"input": {"turn_detection": detection}}}}
        )
        await session.handle_event({"type": "response.create"})
        await asyncio.wait_for(llm.stalled.wait(), 5)
        first = session.response.response_id
        session.feed_audio(np.concatenate([tone(0.8), silence(0.7)]))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if events[-1]["type"] == "error":
                break
        assert events[-1]["error"]["code"] == "conversation_already_has_active_response"
        assert session.response.response_id == first
        await session.close()

    asyncio.run(run())


def test_replies_outside_the_conversation():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="support")], [LlmDelta(text="Sure.")]], delay=0.02)
        session, events = make_session(FakeSTT([]), llm, transport="websocket")
        await session.handle_event({"type": "conversation.item.create", "item": user_text("hi", id="item_1")})
        await session.handle_event({"type": "conversation.item.create", "item": user_text("my bill is wrong")})
        await session.handle_event(
            {
                "type": "response.create",
                "response": {
                    "conversation": "none",
                    "metadata": {"topic": "classification"},
                    "output_modalities": ["text"],
                    "instructions": "Classify.",
                    "input": [{"type": "item_reference", "id": "item_1"}, user_text("Which team?")],
                },
            }
        )
        await session.handle_event({"type": "response.create"})  # beside it, in the conversation
        for _ in range(100):
            await asyncio.sleep(0.01)
            if types(events).count("response.done") == 2:
                break
        assert llm.requests[0]["messages"] == [
            {"role": "system", "content": "Classify."},
            {"role": "user", "content": "hi"},
            {"role": "user", "content": "Which team?"},
        ]
        side, main = sorted(
            (e["response"] for e in events if e["type"] == "response.done"),
            key=lambda response: response["conversation_id"] is not None,
        )
        assert side["metadata"] == {"topic": "classification"} and side["conversation_id"] is None
        assert side["output"][0]["content"] == [{"type": "output_text", "text": "support"}]
        assert main["conversation_id"] == session.conversation_id and main["metadata"] is None
        # Nothing of it joined the conversation.
        added = [e["item"]["id"] for e in events if e["type"] == "conversation.item.added"]
        assert side["output"][0]["id"] not in added and len(session.items) == 3

        before = len(events)
        await session.handle_event(
            {"type": "response.create", "response": {"input": [{"type": "item_reference", "id": "gone"}]}}
        )
        assert types(events[before:]) == ["error"]
        assert events[-1]["error"]["param"] == "response.input[0].id" and session.response is None

    asyncio.run(run())


def test_side_replies_are_limited():
    async def run():
        session, events = make_session(FakeSTT([]), StallingLLM(["One. "]), transport="websocket")
        for _ in range(5):
            await session.handle_event({"type": "response.create", "response": {"conversation": "none"}})
        assert events[-1]["error"]["code"] == "too_many_responses"
        await session.close()

    asyncio.run(run())


def test_a_whole_recording_is_a_message_the_next_reply_reads():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Noon.")]])
        stt = FakeSTT(["what time is it"])
        session, events = make_session(stt, llm, transport="websocket")
        audio = encode_audio(np.zeros(WIRE_RATE, dtype=np.int16))
        content = [{"type": "input_audio", "audio": audio}, {"type": "input_text", "text": "Be brief."}]
        await session.handle_event(
            {"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": content}}
        )
        await session.handle_event({"type": "response.create"})
        await settle(session)
        assert abs(stt.calls[0] - RATE) < 100  # 1 s, at the speech model's rate
        assert llm.requests[0]["messages"][-1] == {"role": "user", "content": "what time is it Be brief."}
        heard = next(e for e in events if e["type"].endswith("transcription.completed"))
        assert heard["content_index"] == 0 and heard["transcript"] == "what time is it"

        for part, param in (
            ({"type": "input_image", "image_url": "data:image/png;base64,AA=="}, "item.content[0].type"),
            ({"type": "input_audio"}, "item.content[0].audio"),
        ):
            item = {"type": "message", "role": "user", "content": [part]}
            await session.handle_event({"type": "conversation.item.create", "item": item})
            assert events[-1]["error"]["param"] == param
        assert len(session.items) == 2

    asyncio.run(run())


@pytest.mark.parametrize("name", ["audio/pcmu", "audio/pcma"])
def test_g711_in_and_out(name):
    async def run():
        stt = FakeSTT(["hi from a phone"])
        session, events = make_session(stt, ScriptedLLM([[LlmDelta(text="Hello.")]]), transport="websocket")
        wire = {"format": {"type": name}}
        await session.handle_event({"type": "session.update", "session": {"audio": {"input": wire, "output": wire}}})
        audio = np.concatenate([silence(0.3), tone(0.8), silence(0.7)])[::2]  # 8 kHz
        for start in range(0, audio.size, 160):
            chunk = encode_audio(audio[start : start + 160], name)
            await session.handle_event({"type": "input_audio_buffer.append", "audio": chunk})
        await settle(session)
        assert len(stt.calls) == 1 and stt.calls[0] > 0.8 * RATE
        deltas = [decode_audio(e["delta"], name) for e in events if e["type"] == "response.output_audio.delta"]
        spoken = np.concatenate(deltas)
        assert abs(spoken.size - 800) <= 16  # 100 ms at 8 kHz
        assert np.abs(spoken).max() > 500

    asyncio.run(run())


def test_g711_codes_survive_a_round_trip():
    every = base64.b64encode(bytes(range(256))).decode()
    for name, quiet in (("audio/pcmu", b"\xff"), ("audio/pcma", b"\xd5")):
        levels = decode_audio(every, name)
        assert (decode_audio(encode_audio(levels, name), name) == levels).all()
        assert levels.max() > 31000 and (np.sort(levels) == np.sort(-levels)).all()
        assert base64.b64decode(encode_audio(np.zeros(1, dtype=np.int16), name)) == quiet
        loud = np.array([-32768, 32767], dtype=np.int16)
        assert (np.abs(decode_audio(encode_audio(loud, name), name).astype(int) - loud) < 700).all()


def test_a_reply_stopped_by_its_token_limit_is_incomplete():
    async def run():
        script = [LlmDelta(text="One two"), LlmDelta(finish_reason="length")]
        session, events = make_session(FakeSTT([]), ScriptedLLM([script]))
        await session.handle_event({"type": "response.create", "response": {"max_output_tokens": 2}})
        await settle(session)
        done = events[-1]["response"]
        assert done["status"] == "incomplete" and done["max_output_tokens"] == 2
        assert done["status_details"] == {"type": "incomplete", "reason": "max_output_tokens"}
        assert done["output"][0]["status"] == "incomplete"

    asyncio.run(run())


def test_playback_events_name_the_reply_that_speaks():
    async def run():
        llm = ScriptedLLM([[LlmDelta(text="Aside.")]])
        session, events = make_session(FakeSTT([]), llm)
        await session.handle_event({"type": "output_audio_buffer.clear"})
        assert events == []  # nothing was ever spoken
        await session.handle_event({"type": "response.create", "response": {"conversation": "none"}})
        await settle(session)
        for _ in range(100):
            if events[-1]["type"] == "response.done":
                break
            await asyncio.sleep(0.01)
        session.track.next_chunk()
        started = events[-1]
        assert started["type"] == "output_audio_buffer.started"
        assert started["response_id"] == events[0]["response"]["id"]

    asyncio.run(run())


def test_kokoro_device_picks_the_gpu():
    from comfystream.voice.engines import onnx_providers

    assert onnx_providers("cpu") == ["CPUExecutionProvider"]
    assert onnx_providers("cuda") == [("CUDAExecutionProvider", {"device_id": 0}), "CPUExecutionProvider"]
    assert onnx_providers("cuda:1") == [("CUDAExecutionProvider", {"device_id": 1}), "CPUExecutionProvider"]
    for bad in ("gpu", "cuda:x", "cpu:1", "cuda:"):
        with pytest.raises(ValueError):
            onnx_providers(bad)
