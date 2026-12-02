# Realtime voice agent runner (`live/voice-agent`)

`comfystream.server.voice_runner` serves a speech-in, speech-out assistant
using the **OpenAI Realtime protocol over WebRTC or WebSocket**. A client
written for that API (for example
[gbaeke/realtime-webrtc](https://github.com/gbaeke/realtime-webrtc)) works once
it points at a reserved Livepeer session URL instead of api.openai.com. The
browser UI lives in a separate repo, `comfystream-voice-ui`.

Use WebRTC for browsers: they get echo cancellation, a jitter buffer and Opus
over UDP. Use WebSocket for server callers (agent frameworks, telephony
bridges): the whole call rides the orchestrator's HTTP proxy, so it needs no
UDP or TURN, and closing the socket hangs up the call on the runner. Every call is
one WebSocket through the session for its whole life: a WebRTC call must have a
[sideband socket](#sideband), or the runner hangs up. When a call ends, the runner stops its paid session.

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
| `POST /realtime` | WebRTC. `Content-Type: application/sdp`, `Authorization: Bearer <client_secret>`. Takes the offer SDP and answers `201` with the answer SDP. |
| `GET /realtime` | WebSocket upgrade. `Authorization: Bearer <client_secret>`, or the subprotocol `openai-insecure-api-key.<client_secret>` that OpenAI's browser clients send. A `model` query parameter is ignored. Bad or reused secrets fail before the upgrade: `401`, `403` on a session mismatch, `426` without an upgrade. |
| `GET /realtime?call_id={session}` | WebSocket upgrade: the [sideband](#sideband) of a WebRTC call. `Authorization: Bearer <sideband secret>`. `404` without such a call, `401` on a wrong secret, `403` on a session mismatch, `409` when one is already attached. |
| `DELETE /realtime/{session}` | Hang up either kind of call. |
| `GET /status`, `GET /healthz` | Engines, voices, capacity, `transports`, per-session stats (including each call's `transport` and whether a `sideband` is attached). |

The client secret is single-use (spent even by a failed attempt), lasts
`--secret-ttl` seconds, and is bound to the minting `Livepeer-Session-Id`. The
orchestrator release callback hangs up the session's call, closing a socket
with code 1000. A WebSocket call is pinged every 20 s, which keeps idle proxies
open and drops a dead caller.

A paid session holds one call. When the call ends (closed socket, closed peer
connection, closed sideband, or `DELETE /realtime/{session}`), the runner frees
its slot and stops the session at the orchestrator, so payment ends with the
call. It posts the stop to the `Livepeer-Session-Control` address the
orchestrator's proxy sent with the session's requests, using the
`Livepeer-Session-Token` beside it. The runner only posts to its own
orchestrator: the `--orchestrator` origin, the callback URL the orchestrator
reports in its heartbeat reply (its `RunnerServiceURL`, which the control
address is built on), and any origin in `--control-origin` /
`VOICE_CONTROL_ORIGINS`. It logs once when it ignores another. `--no-stop-session-on-hangup` /
`VOICE_STOP_SESSION_ON_HANGUP=0` keeps the session, so a caller can mint a new
secret and call again inside it. A failed SDP negotiation and the orchestrator's
own release never send a stop.

The reservation holder should still release what it reserved: the stop is
best-effort, and the runner cannot send it when it was reached without the
orchestrator's headers.

## Sideband

A WebRTC call uses the session only for `POST /session` and the SDP exchange.
After that, audio and events flow directly between the client and the runner,
and nothing passes through the orchestrator. From livepeer/node v1.0.9 the
orchestrator releases a persistent session 30 s after its last forwarded
request finishes, so it would end the call. An open WebSocket through the
session's proxy counts as a request in flight for as long as it stays open.

So whoever reserved the session opens one, right after the SDP answer:

```
GET {app_url}/realtime?call_id={session id}     (WebSocket upgrade)
Authorization: Bearer {sideband.secret from POST /session}
```

`POST /session` returns `sideband: {secret, path, grace_s}`. The secret is for the
reservation holder: a backend that forwards the `/session` reply to a browser
must remove it first. It works for one socket at a time, for that call only.

On the sideband:

- The runner first sends `{"type": "sideband.attached", "session": {...}}` with
  the call's stats. Events sent before the attach went to the data channel only.
- Every later server event is mirrored, in the same JSON as on `oai-events`.
  There is no audio.
- Client events are accepted (`session.update`, `conversation.item.create`,
  `response.create`, ...), so a server can answer tool calls there.
- Either side closing ends the other. If the socket closes, the runner hangs up
  the call at once: nobody is watching the paid session. If the call ends, the
  runner closes the socket with code 1000.

The sideband is not optional. A WebRTC call that has no sideband within
`--sideband-grace` / `VOICE_SIDEBAND_GRACE_S` of the SDP answer (20 s, under the
orchestrator's 30 s) is hung up. So a WebRTC client written for OpenAI needs a
server beside it that holds the sideband, as the voice UI backend does. A client
with no such server uses the WebSocket transport, where the one socket is the call.

The sideband is tested against the runner with a real WebRTC peer. It is not
yet tested through an orchestrator's proxy on a paid session.

## Events

The client sends:
- `session.update`
- `input_audio_buffer.append` (WebSocket only), `.commit` and `.clear`
- `output_audio_buffer.clear` (WebRTC only)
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
- `response.audio.delta` (WebSocket only) and `response.audio.done`
- `response.function_call_arguments.done`
- `response.done`
- `conversation.item.truncated`
- `output_audio_buffer.started`, `.stopped` and `.cleared` (WebRTC only)
- `error`

How audio moves depends on the transport:

| | WebRTC | WebSocket |
| --- | --- | --- |
| Mic in | Media track, any rate | `input_audio_buffer.append`: base64 PCM16, 24 kHz mono, little-endian. At most 4 MiB per frame |
| Speech out | Media track, 48 kHz, paced in real time | `response.audio.delta`: base64 PCM16, 24 kHz, about 200 ms each, sent as fast as TTS makes it |
| Barge-in | The runner flushes queued speech and sends `output_audio_buffer.cleared` | The runner cancels the response; the caller stops its own playback and sends `conversation.item.truncate` |

Only `pcm16` is accepted for `input_audio_format` and `output_audio_format`.

`conversation.item.truncate {item_id, content_index: 0, audio_end_ms}` cuts an
assistant item's transcript back to the audio the caller heard, so the model's
context doesn't hold words that were never played. The transcript is rebuilt
from the sentences actually synthesized: those heard in full, plus a
word-boundary prefix of the one playing at `audio_end_ms` (proportional to its
characters). Text the LLM streamed ahead of TTS is dropped. `audio_end_ms` up
to 200 ms past the audio sent counts as the end; further past is an error.

On a cancel (barge-in, `response.cancel`, or a superseding `response.create`), a
sentence that finishes synthesizing afterwards is dropped, never queued or sent.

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

The orchestrator proxies HTTP: `/session`, the WebRTC SDP exchange, and the
WebSocket upgrade. A WebSocket call stays on that path end to end. The upgrade
through the proxy is shown by livepeer-gateway's `ping-pong` example on a
discovery URL; it is not yet tested on a paid session's `app_url`. WebRTC media
goes directly between the client and the runner host, so the host must accept
inbound UDP from clients. Behind NAT or a strict firewall,
add a TURN server, either as JSON in `--ice-servers` / `VOICE_ICE_SERVERS`
(`[{"urls":"turn:turn.example:3478","username":"u","credential":"c"}]`) or as
comma-separated URLs. The runner returns the same list to clients in the
`/session` response.

## Tests

- `test/test_voice_agent.py`: VAD, session validation, chat mapping, voice
  turns, the tool round trip, barge-in, manual commit, failures, and the
  WebSocket audio path (appends, deltas, truncate, the playback clock).
- `test/test_voice_runner.py`: session minting and auth, a real aiortc peer
  doing a full voice turn with a tool call over WebRTC, and the same turn over a
  WebSocket, plus upgrade auth and hangup. The sideband: auth, mirrored events,
  both directions of hangup, the paid-session stop and its origin check, the
  grace period, and the SDK's stop call against a local route.
