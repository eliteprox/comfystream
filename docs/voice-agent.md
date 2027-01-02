# Realtime voice agent runner (`live/voice-agent`)

`comfystream.server.voice_runner` serves a speech-in, speech-out assistant
using the [OpenAI Realtime API](https://developers.openai.com/api/docs/guides/realtime)
over WebRTC or WebSocket. A client written for that API works once it points at
a reserved Livepeer session URL instead of api.openai.com. The
[differences](#differences-from-openai) are listed below. Clients of OpenAI's
[retired beta](#the-retired-beta) keep working too. The browser UI lives in a
separate repo, `comfystream-voice-ui`.

Use WebRTC for browsers: they get echo cancellation, a jitter buffer and Opus
over UDP. Use WebSocket for server callers (agent frameworks, telephony
bridges): the whole call rides the orchestrator's HTTP proxy, so it needs no
UDP or TURN, and closing the socket hangs up the call on the runner. A WebRTC
call needs its paid session [kept alive](#keeping-the-session-alive) by whoever
reserved it. When a call ends, the runner stops its paid session.

```
mic ─WebRTC─▶ InboundResampler (16 kHz) ─▶ ServerVad ─▶ faster-whisper ─▶ user item
                                               │ speech_started = barge-in: cancel reply, flush audio
assistant item ◀─ OpenAI-compatible chat (streamed, tools) ─▶ sentence chunks ─▶ Kokoro ─▶ SpeechTrack ─WebRTC─▶ speaker
                                   events ⇄ "oai-events" data channel ⇄ client
```

## Surfaces

| Route                           | Purpose                                                                                                                                                                                                                                                                                                                                                                          |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /realtime/client_secrets` | Mint a single-use secret (60 s TTL) for the caller's `Livepeer-Session-Id`. The body is OpenAI's: `{"session": {...}, "expires_after": {"seconds": ...}}`, both optional, with any `session.update` field in `session`. The response is `{value, expires_at, session, ice_servers}`. `expires_after` can shorten the TTL, not lengthen it, because a secret holds a call's slot. |
| `POST /session`                 | The same for a client of the [retired beta](#the-retired-beta).                                                                                                                                                                                                                                                                                                                  |
| `POST /realtime`                | WebRTC. `Content-Type: application/sdp`, `Authorization: Bearer <secret>`, or `?client_secret=<secret>` through a proxy that drops `Authorization` (livepeer-builder's session proxy does). Takes the offer SDP and answers `201` with the answer SDP.                                                                                                                           |
| `GET /realtime`                 | WebSocket upgrade. `Authorization: Bearer <secret>`, or the subprotocol `openai-insecure-api-key.<secret>` that OpenAI's browser clients send. A `model` query parameter is ignored. Bad or reused secrets fail before the upgrade: `401`, `403` on a session mismatch, `426` without an upgrade.                                                                                |
| `DELETE /realtime/{session}`    | Hang up either kind of call.                                                                                                                                                                                                                                                                                                                                                     |
| `GET /status`, `GET /healthz`   | Engines, voices, capacity, `transports`, per-session stats (including each call's `transport`). `GET /healthz` is the keepalive path.                                                                                                                                                                                                                                            |
| `GET /openapi.json`             | The OpenAPI 3.1 document for these routes and every event, with this runner's voices.                                                                                                                                                                                                                                                                                            |

The client secret is single-use (spent even by a failed attempt), lasts
`--secret-ttl` seconds, and is bound to the minting `Livepeer-Session-Id`. The
orchestrator release callback hangs up the session's call, closing a socket
with code 1000. A WebSocket call is pinged every 20 s, which keeps idle proxies
open and drops a dead caller.

A paid session holds one call. When the call ends (closed socket, closed peer
connection, orchestrator release, or `DELETE /realtime/{session}`), the runner frees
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

## Keeping the session alive

From livepeer/node v1.0.9 the orchestrator releases a persistent session 30 s
after the last request through its session proxy finishes. An open request,
such as a WebSocket, counts for as long as it stays open.

- **WebSocket call:** the call is one open request, so it holds the session by
  itself. Nothing else is needed.
- **WebRTC call:** the session carries only the secret's request and the SDP
  exchange. Audio and events then flow directly between the client and the
  runner, so whoever reserved the session sends a request through it more often
  than every 30 s, for as long as the call should last:

  ```
  GET {app_url}/healthz      every 20 s
  ```

  The runner advertises this path as `"keepalive": "/healthz"` in its
  registration metadata, following the live runner standard's optional
  session `keepalive` key. A session opened through livepeer-builder's engine
  (`POST /v1/sessions`, `releases/m4`) needs none of this from its caller: the
  engine reads the declared path and sends `GET {app_url}/healthz` every 10 s
  while nothing is open through its proxy, and `max_duration_s` caps what a
  forgotten call costs.

  When the keepalives stop, the orchestrator releases the session (reason
  `idle_timeout`), its release callback reaches the runner, and the runner hangs
  up. When the browser drops, the peer connection closes and the runner hangs up
  and stops the paid session itself.

Tested live on livepeer/node v1.0.10 (December 2, 2026): a reservation with no
open request was released before 45 s with `idle_timeout`; a silent WebSocket
call held its session for over 4 minutes; and a request every 20 s held a
session for 80 s.

## Events

Every event and its fields are in the runner's OpenAPI document, as
`ClientEvent` (what the client sends) and `ServerEvent` (what the runner sends).
Read it at `GET /openapi.json`, or in the `CLIENT_EVENTS` and `SERVER_EVENTS`
tables of `src/comfystream/openapi/voice.py`. The document also gives the limits
on session settings. It and the runner both take them from
`src/comfystream/voice/protocol.py`.

How audio moves depends on the transport:

|            | WebRTC                                                                   | WebSocket                                                                                                                   |
| ---------- | ------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| Mic in     | Media track, any rate                                                    | `input_audio_buffer.append`: base64 audio in the session's input format. At most 16 MiB per frame                           |
| Speech out | Media track, 48 kHz, paced in real time                                  | `response.output_audio.delta`: base64 audio in the session's output format, about 200 ms each, sent as fast as TTS makes it |
| Barge-in   | The runner flushes queued speech and sends `output_audio_buffer.cleared` | The runner cancels the response; the caller stops its own playback and sends `conversation.item.truncate`                   |

The formats are `audio/pcm` (PCM16, 24 kHz, little-endian; the default),
`audio/pcmu` and `audio/pcma` (G.711, 8 kHz), all mono.

`conversation.item.truncate {item_id, content_index: 0, audio_end_ms}` cuts an
assistant item's transcript back to the audio the caller heard, so the model's
context doesn't hold words that were never played. The transcript is rebuilt
from the sentences actually synthesized: those heard in full, plus a
word-boundary prefix of the one playing at `audio_end_ms` (proportional to its
characters). Text the LLM streamed ahead of TTS is dropped. `audio_end_ms` up
to 200 ms past the audio sent counts as the end; further past is an error.

On a cancel (barge-in or `response.cancel`), a sentence that finishes
synthesizing afterwards is dropped, never queued or sent. The reply still sends
the `.done` events of what it had opened, then `response.done` with the status
`cancelled`.

The conversation has one reply in progress at a time: a second `response.create`
is refused with `conversation_already_has_active_response`. Replies with
`conversation: "none"` run beside it, up to four at once, and leave the
conversation as it was. `input` gives a reply its own context.

A reply waits for the transcripts of the messages it reads. So a push-to-talk
client can send `input_audio_buffer.commit` and `response.create` together, and
a whole recording can be sent as `input_audio` content in
`conversation.item.create`.

Tools run on the client, as in the OpenAI API. Function calls come back as
`function_call` items in `response.done`. The client answers with
`conversation.item.create {type: "function_call_output"}` and then
`response.create`.

`turn_detection` is `server_vad` (energy-based; `threshold` maps 0..1 onto -60..-10
dBFS), `semantic_vad`, or `null`. With `null` the client ends each turn with
`input_audio_buffer.commit` and asks for the reply with `response.create`.

### Differences from OpenAI

`test/test_voice_openai_sdk.py` holds the guide's conversation with OpenAI's own
Python client, and checks every event against that client's types.

| Setting or event                                                                                                    | Here                                                                                                                              |
| ------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `semantic_vad`                                                                                                      | Turns still end on silence, not on meaning. `eagerness` picks how long: `high` 400 ms, `medium` and `auto` 800 ms, `low` 1,200 ms |
| `model`                                                                                                             | Accepted and ignored. The runner serves one model, and `session.model` names it                                                   |
| `noise_reduction`, `tracing`, `truncation`, `reasoning`, `parallel_tool_calls`, `transcription.model` and `.prompt` | Accepted, without effect. `session.updated` reports what is in force                                                              |
| `transcription: null`                                                                                               | Speech is still transcribed, because the language model reads the text. Transcription events are always sent                      |
| `prompt`, `include` (log probabilities), `idle_timeout_ms`, MCP tools, `input_image`                                | Refused with an `error` that names the field                                                                                      |
| Unknown settings, including the beta's flat names                                                                   | Refused with `unknown_parameter`                                                                                                  |
| `session.type: "transcription"`                                                                                     | Refused. This runner only holds conversations                                                                                     |
| `conversation.item.retrieve`                                                                                        | Returns the transcript, not the audio                                                                                             |
| `rate_limits.updated`                                                                                               | Never sent: there are no rate limits                                                                                              |
| `temperature`                                                                                                       | Still a setting, as in the beta                                                                                                   |
| `voice`                                                                                                             | Can change at any time                                                                                                            |

### The retired beta

OpenAI's beta had flat settings (`voice`, `modalities`, `input_audio_format`)
and other event names (`response.audio.delta`, `conversation.item.created`). A
call set up with `POST /session` speaks it, on either transport, so existing
clients need no change. Its response is the flat `realtime.session` with
`client_secret {value, expires_at}` and `ice_servers`. Three behaviors stay with it:

- a manual `input_audio_buffer.commit` is answered without `response.create`;
- `response.create` replaces a reply in progress;
- a reply cut short sends only `response.done`.

`src/comfystream/voice/beta.py` holds every beta name and translates at the
edge. The conversation itself only knows the current API. New clients use
`POST /realtime/client_secrets`.

## Engines

| Role | Default                                                                                                                                                                                     | Flag / env                                                                                                                                                    |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| STT  | faster-whisper `large-v3-turbo`, CUDA fp16                                                                                                                                                  | `--stt-model`, `--stt-device` (`cpu`, `cuda` or `cuda:N`), `--stt-compute-type`                                                                               |
| LLM  | any OpenAI-compatible `/v1/chat/completions` (streamed, tools)                                                                                                                              | `--llm-url`, `--llm-model` (required), `VOICE_LLM_API_KEY`                                                                                                    |
| TTS  | Kokoro v1.0 on onnxruntime. OpenAI voice names map to Kokoro voices, and Kokoro ids work directly. `VOICE_QWEN_TTS_PATH` uses Qwen3 instead, whose one speaker answers to every OpenAI name | `--tts-model`, `--tts-voices`, `--voice`, `--tts-device` (Kokoro: `cpu`, `cuda` or `cuda:N`), `--qwen-tts-device` (`VOICE_QWEN_TTS_DEVICE`, default `cuda:0`) |

Tool calling needs a model and server that support it. For example, vLLM with
Qwen2.5 needs `--enable-auto-tool-choice --tool-call-parser hermes`.

## Run

```sh
# Dev, no orchestrator:
pip install -e ".[voice,live-runner]"
python -m comfystream.server.voice_runner --orchestrator "" \
  --llm-url http://127.0.0.1:8000/v1 --llm-model Qwen/Qwen2.5-7B-Instruct \
  --tts-model kokoro-v1.0.onnx --tts-voices voices-v1.0.bin
```

In Docker, registered with an orchestrator: [Deploy the voice agent](deploy-voice-agent.md).

## Advertise the OpenAPI document

Discovery can carry the address of an app's OpenAPI document (`openapi_url`, livepeer/node
v1.0.11 and later), and a client can use it to tell what a runner serves before paying for a
call. The document is served by the runner itself, on the runner's own domain, at a
control-plane route: a free GET that is never a metered inference call.

1. The voice runner serves its document at `GET /openapi.json` on its own port; the catalog
   runner serves each app's at `GET /catalog/{app}/openapi.json` (and every app in one document
   at `GET /openapi.json`). The bytes are exactly what `website/schemas/` ships; regenerate the
   copies and the digest manifest with `python scripts/write_schemas.py` after changing a
   document. `python -m comfystream.openapi OUT` writes the same files locally. The voice
   document lists no voices, because they depend on the deployment; `GET /status` has them.
2. Point the advertised address at the runner's own domain. The runner listens on loopback, so
   the address clients reach is the one the orchestrator proxies: set `VOICE_OPENAPI_URL` (or
   `--openapi-url`) to `https://<orchestrator-domain>/apps/live/voice-agent/app/openapi.json`
   for the voice agent, or `openapi_url` on a model in the catalog runner's deployment file to
   `https://<orchestrator-domain>/apps/<app>/app/catalog/<model>/openapi.json`, which
   [its deployment](deploy-catalog.md) does for you. The address must be https. The same-domain
   rule: the document's domain is the capability's own domain; no separate host serves
   documents.
3. The registered address is the single source of truth. Discovery reports the runner's
   `openapi_url` as registered, and clients read the fetch location from that field; they
   never reconstruct it from the app's address or any other source. The sanity checks on
   registration (public https, no embedded credentials) only keep a mistyped address from
   becoming the registered one.
4. The installed `livepeer-gateway` SDK must have `register_runner(openapi_url=...)`. An older one
   stops the runner at startup with a `TypeError`. Leave the address empty until the image has it.

A request through the orchestrator's app proxy is accounted like any other request the
orchestrator forwards for that app; the schema route itself runs no model and starts no
session work on the runner. If an operator requires the document fetch to cost nothing at all,
the runner's loopback port can serve it directly on the host.

## The shared LLM

The compose file's `local-llm` profile runs one vLLM server, `voice-llm` (Qwen2.5-7B), with
two possible users:

- **The voice agent** calls it directly at `http://127.0.0.1:8000/v1`. These calls
  stay on the host and cost nothing on the network.
- **The network**, with the profile `network-chat` and the orchestrator on the same host,
  reaches it as the app `chat`, through the orchestrator, at a
  fixed price per reply. `voice-llm-register` registers it like the other runners,
  so the orchestrator needs no configuration file or restart, only `127.0.0.1` in
  its `RunnerGrants`. The app is listed while `voice-llm-ready`, the live runner
  standard's health check, reports that real replies work. Stop
  `voice-llm-register` to withdraw the app; `voice-llm` keeps serving voice calls.

The orchestrator sends at most 4 network chats at once and the server runs 8
replies at once, so a voice call doesn't wait in line behind network chats. They
do share the GPU, so a busy server answers more slowly.

The app's price, capacity and description come from `configs/voice-llm/runner.toml`.
After changing the server's image, model, context or tool parser, update that file
and restart `voice-llm-ready` and `voice-llm-register`.

## Network

The orchestrator proxies HTTP: the secret's request, the WebRTC SDP exchange, and the
WebSocket upgrade. A WebSocket call stays on that path end to end. Tested on a
paid session's `app_url` on December 8, 2026: a spoken question sent as
`input_audio_buffer.append` was transcribed, answered through a client tool
call and spoken back, 5.4 s from reservation to the last reply. WebRTC media
goes directly between the client and the runner host, so the host must accept
inbound UDP from clients. Behind NAT or a strict firewall,
add a TURN server, either as JSON in `--ice-servers` / `VOICE_ICE_SERVERS`
(`[{"urls":"turn:turn.example:3478","username":"u","credential":"c"}]`) or as
comma-separated URLs. The runner returns the same list to clients with the
secret.

## Tests

- `test/test_voice_agent.py`: VAD, session and reply settings, chat mapping,
  voice turns, the tool round trip, barge-in, manual commit, replies outside the
  conversation, whole recordings, failures, and the WebSocket audio path
  (appends, deltas, G.711, truncate, the playback clock).
- `test/test_voice_openai_sdk.py`: OpenAI's own client against the runner.
- `test/test_voice_beta.py`: the retired beta's settings, events and turn-taking.
- `test/test_voice_runner.py`: session minting and auth, a real aiortc peer
  doing a full voice turn with a tool call over WebRTC, and the same turn over a
  WebSocket, plus upgrade auth and hangup. A WebRTC call with no deadline that
  ends on hangup, orchestrator release or peer close; the paid-session stop and
  its origin check; and the SDK's stop call against a local route.
- `test/test_voice_openapi.py`: the OpenAPI document against the runner. Its
  operations are the app's routes, its events are the ones the agent handles and
  sends, real events and HTTP answers match their schemas with no extra fields,
  and the runner accepts the session settings it allows and refuses those
  outside its limits. Adding a route, an event or a field without documenting it
  fails here.
