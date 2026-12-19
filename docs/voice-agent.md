# Realtime voice agent runner (`live/voice-agent`)

`comfystream.server.voice_runner` serves a speech-in, speech-out assistant
using the **OpenAI Realtime WebRTC protocol**. A client written for that API
(for example [gbaeke/realtime-webrtc](https://github.com/gbaeke/realtime-webrtc))
works once it points at a reserved Livepeer session URL instead of
api.openai.com. The browser UI lives in a separate repo,
`comfystream-voice-ui`.

```
mic ─WebRTC─▶ InboundResampler (16 kHz) ─▶ ServerVad ─▶ faster-whisper ─▶ user item
                                               │ speech_started = barge-in: cancel reply, flush audio
assistant item ◀─ OpenAI-compatible chat (streamed, tools) ─▶ sentence chunks ─▶ Kokoro ─▶ SpeechTrack ─WebRTC─▶ speaker
                                   events ⇄ "oai-events" data channel ⇄ client
```

## Surfaces

| Route | Purpose |
| --- | --- |
| `POST /session` | Mint a single-use `client_secret` (60 s TTL) for the caller's `Livepeer-Session-Id`. The body is any `session.update` field (`voice`, `instructions`, `tools`, `turn_detection`, ...). The response has the OpenAI `realtime.session` shape plus `ice_servers`. |
| `POST /realtime` | `Content-Type: application/sdp`, `Authorization: Bearer <client_secret>`. Takes the offer SDP and answers `201` with the answer SDP. |
| `DELETE /realtime/{session}` | Hang up. |
| `GET /status`, `GET /healthz` | Engines, voices, capacity, per-session stats. |

The orchestrator release callback hangs up the session's call.

## Events

The client sends:
- `session.update`
- `input_audio_buffer.commit` and `.clear`
- `output_audio_buffer.clear`
- `conversation.item.create`, `.delete`, `.retrieve` and `.truncate`
- `response.create` (accepts per-response overrides) and `response.cancel`

The server sends:
- `session.created` and `.updated`
- `input_audio_buffer.speech_started`, `.speech_stopped` and `.committed`
- `conversation.item.created` and `.deleted`
- `conversation.item.input_audio_transcription.completed` and `.failed`
- `response.created`
- `response.output_item.added` and `.done`
- `response.content_part.added` and `.done`
- `response.audio_transcript.delta` and `.done`
- `response.text.delta` and `.done`
- `response.audio.done`
- `response.function_call_arguments.done`
- `response.done`
- `output_audio_buffer.started`, `.stopped` and `.cleared`
- `error`

Audio travels on the media tracks. `input_audio_buffer.append` (base64 audio
over the data channel) is rejected.

Tools run on the client, as in the OpenAI API. Function calls come back as
`function_call` items in `response.done`. The client answers with
`conversation.item.create {type: "function_call_output"}` and then
`response.create`.

`turn_detection` accepts `server_vad` (energy-based, and `threshold` maps
0..1 onto -60..-10 dBFS) or `null` for manual commits.

## Engines

| Role | Default | Flag / env |
| --- | --- | --- |
| STT | faster-whisper `large-v3-turbo`, CUDA fp16 | `--stt-model`, `--stt-device`, `--stt-compute-type` |
| LLM | any OpenAI-compatible `/v1/chat/completions` (streamed, tools) | `--llm-url`, `--llm-model` (required), `VOICE_LLM_API_KEY` |
| TTS | Kokoro v1.0 on onnxruntime. OpenAI voice names map to Kokoro voices, and Kokoro ids work directly | `--tts-model`, `--tts-voices`, `--voice` |

Tool calling needs a model and server that support it. For example, vLLM with
Qwen2.5 needs `--enable-auto-tool-choice --tool-call-parser hermes`.

## Run

```sh
# Dev, no orchestrator:
pip install -e ".[voice,live-runner]"
python -m comfystream.server.voice_runner --orchestrator "" \
  --llm-url http://127.0.0.1:8000/v1 --llm-model Qwen/Qwen2.5-7B-Instruct \
  --tts-model kokoro-v1.0.onnx --tts-voices voices-v1.0.bin

# Docker, registered with the orchestrator:
docker compose -f docker-compose.live-runner.yml build
VOICE_LLM_MODEL=Qwen/Qwen2.5-7B-Instruct LIVEPEER_ORCH_SECRET=... \
  docker compose -f docker-compose.voice-runner.yml up -d --build
```

## Network

The orchestrator proxies only the HTTP calls (`/session` and `/realtime`).
WebRTC media goes directly between the client and the runner host, so the
host must accept inbound UDP from clients. Behind NAT or a strict firewall,
add a TURN server, either as JSON in `--ice-servers` / `VOICE_ICE_SERVERS`
(`[{"urls":"turn:turn.example:3478","username":"u","credential":"c"}]`) or as
comma-separated URLs. The runner returns the same list to clients in the
`/session` response.

## Tests

- `test/test_voice_agent.py`: VAD, session validation, chat mapping, voice
  turns, the tool round trip, barge-in, manual commit, and failures.
- `test/test_voice_runner.py`: session minting and auth, plus a real aiortc
  peer doing a full voice turn with a tool call over WebRTC.
