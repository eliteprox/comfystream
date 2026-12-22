# Handoff: a voice-call client for `live/voice-agent` in aquareum/livepeer

> **Update, 15 December 2026.** The runner now speaks OpenAI's current Realtime API as well as the
> retired beta this document describes. Everything below still works: `POST /session` sets up a beta
> call. For new code, use `POST /realtime/client_secrets` and the current names
> (`response.output_audio_transcript.delta`, nested `audio` settings), in `docs/voice-agent.md`.
> With them, `semantic_vad`, G.711 and token usage are available. The deployed runner has this only
> once its image is rebuilt.

For the agent who will build voice calls into
[aquareum/livepeer](https://github.com/aquareum/livepeer) (surveyed at `9a691da`,
8 December 2026) on top of the ComfyStream voice runner. Read this whole file,
then `docs/voice-agent.md` in this repo (the runner's protocol reference), then
livepeer-builder-core `releases/m4` `docs/contracts/engine.md` § "Persistent
sessions" (the engine's session API, which this design is built on), then
aquareum's `CLAUDE.md`, whose rules win inside that repo.

---

## 1. What exists and works today

`live/voice-agent` is a persistent Livepeer app that speaks the **OpenAI Realtime
protocol** over WebRTC or WebSocket. Inside the runner: faster-whisper STT, an
OpenAI-compatible LLM with tool calls (Qwen2.5-7B-Instruct-AWQ on vLLM), and
Kokoro TTS, with server VAD and barge-in.

| Item | Where |
| --- | --- |
| Runner code | `eliteprox/comfystream`, branch `feat/voice-agent-runner` (`src/comfystream/server/voice_runner.py`, `src/comfystream/voice/`) |
| Protocol reference | `docs/voice-agent.md` (routes, transports, keepalive). Events and their fields: `src/comfystream/openapi/voice.py`, or `GET /openapi.json` on a runner that has it |
| Engine sessions | `NE-Build-Track/livepeer-builder-core`, branch **`releases/m4`** (at `4e5fbce5`, 8 December 2026): `POST /v1/sessions`, the session proxy, the WebSocket relay, the engine-held keepalive (ISS-27, D70) |
| Working reference client | `eliteprox/comfystream-voice-ui` (private; ask the owner): reserves with livepeer-gateway directly, relays SDP, browser page with WebRTC, client tools, transcripts and barge-in. It predates engine sessions; use it for the browser side only |
| Live runner | Orchestrator `https://ai1.eliteencoder.net:8936`, **already in aquareum's `deploy/config/discovery.toml`**. App `live/voice-agent`, capacity 1, RTX 3090 Ti, priced per second (about $0.000001 an hour), metadata `"keepalive": "/healthz"` |

Verified on 8 December 2026 against the deployed runner, with sessions reserved
through livepeer-gateway and a remote signer (not yet through the engine):
- **Paid WebRTC call** (aiortc peer on the runner's host): spoken question in, then STT, a `get_weather` tool call, and the spoken answer back on the media track. ICE `completed`, 5.8 s from reservation to the last reply. The silent call was then held to 56 s by `GET /healthz` every 20 s. On hangup the runner stopped the paid session itself.
- **Paid WebSocket call**: the same turn with audio as `input_audio_buffer.append`, 5.4 s. A second WebSocket call authenticated with the browser subprotocol `openai-insecure-api-key.<secret>` and no `Authorization` header.
- **CORS** through a paid `app_url`: preflights for `/session` and `/realtime` answered 204 with `*`.
- The voice modules in the deployed image match the branch, and the 29 runner tests pass.

Not verified: any call through the engine's session proxy (§4), and WebRTC from a client off the runner's host (§6).

## 2. The runner's surface

Paths are relative to the session's app. Through the engine that is
`{proxy_path}` = `/v1/sessions/{id}/app` on the engine.

| Call | Use |
| --- | --- |
| `POST /session` | Body: any `session.update` fields (`instructions`, `voice`, `tools`, `tool_choice`, `turn_detection`, `temperature`). Returns the `realtime.session` object plus `client_secret {value, expires_at}` and `ice_servers`. The secret is single-use, lasts 60 s, and is bound to this Livepeer session. 503 when the runner is busy. |
| `POST /realtime?client_secret=<secret>` | WebRTC. `Content-Type: application/sdp`, body is the offer; 201 with the answer SDP. Events flow on the `oai-events` data channel. **Use the query form through the engine:** its proxy drops `Authorization` (`_NOT_TO_APP` in `contracts/sessions.py`). The query form needs `eliteprox/comfystream` `feat/voice-agent-runner` ≥ the commit that adds it; see §7. |
| `GET /realtime` (WebSocket) | Subprotocol `openai-insecure-api-key.<secret>`, which the engine's relay passes through. Audio is base64 PCM16 at 24 kHz mono, both ways. |
| `GET /healthz` | The keepalive path, declared in the runner's metadata. The engine uses it on its own (§4). |
| `DELETE /realtime/{session}` | Hang up. Not needed with the engine: close the engine session instead. |

Events are OpenAI's (listed in the `CLIENT_EVENTS` and `SERVER_EVENTS` tables of
`src/comfystream/openapi/voice.py`). Tools run **on the client**: read `function_call` items in `response.done`, send
`conversation.item.create {type: "function_call_output", call_id, output}`, then
`response.create`.

Gaps compared with OpenAI:
- `semantic_vad` is not supported.
- The `model` field is ignored: the runner has one LLM.
- `response.done` carries no token usage.
- Audio formats are `pcm16` only.

## 3. Where it fits in aquareum (from its code at `9a691da`)

- **The client only talks to the engine.** The app reaches livepeer-builder-core over REST with the user's builder key, held server-side in the sealed session cookie. No key or token may reach a browser or phone (`CLAUDE.md`, the Data section).
- **aquareum's engine pin has no sessions.** It is pinned to `4b900e4` (`release.config.json`), where `POST /v1/sessions` answers 501 (R2, ISS-27 in `docs/engine-requests.md`). **Re-pin to `releases/m4`** (record the commit in `release.config.json`, the one place it lives). The engine guide notes a livepeer/node pin for sessions, so check the bundle's signer and discovery pin (`eee09c4`) against what `releases/m4` asks for.
- **Live sessions and character calls are mocked today:** `startLiveSession`, `stopLiveSession`, `startCall`, `endCall` (`packages/api-client/src/data-sources.ts`; `index.ts` around line 1262). No `RTCPeerConnection` or `WebSocket` code exists yet.
- **The stopgap `generation/session.ts` (`docs/generation.md` §17) is not the pattern to copy for voice.** It opens persistent apps as jobs and calls `app_url` itself. On `releases/m4` a job never reaches a persistent runner (P1), and aquareum's own `docs/research/engine.md` says "Do not offer persistent apps as jobs". Voice goes through `POST /v1/sessions` and `proxy_path`. The caller never sees `app_url` or `control_url` (D9, P2).
- **Where voice goes in the product:** Characters → Call, voice mode.
  - Route `/characters/[slug]/call`, screen `packages/user-app/src/characters/call-screen.tsx` (mock UI). `CharacterCall` already has `mode: "voice" | "video"`.
  - `docs/characters.md` §9 and `docs/memory.md` say a character has no voice yet. A character's description becomes the session's `instructions`, and its voice becomes `voice` (pick from the runner's `GET /status` voices, read through the proxy).
- **Placement:** `packages/config/src/surfaces.ts` puts `live/voice-agent` (persistent) on `realtime-session`, surface `live`; the studio filters it out. Runner metadata is not read by the app. Add a rule or an operator override so it lands on `characters`, with tests in `surfaces.test.ts`, and a `KNOWN` entry in `lib/capability-menu.ts`.
- **API and mobile:**
  - Every UI action is an API-client function plus an operation in `apps/web/lib/public-api/operations.ts`; `open_session`, `update_session` and `close_session` already exist there.
  - Run `corepack pnpm mobile:generate` (regenerates `docs/mobile/openapi.json`, Swift and Kotlin; CI fails if stale).
  - Keep `docs/data-sources.md` and `docs/ui-actions.md` current.

## 4. Session lifetime and money: the engine does it (`releases/m4`)

From `docs/contracts/engine.md` § "Persistent sessions" and `contracts/sessions.py` on `releases/m4`:

- **Open:** `POST /v1/sessions {app: "live/voice-agent", max_duration_s, idle_timeout_s, keepalive_path?, relay: "verbatim", operation_ref?}`, with the user's builder key (`jobs.run`). It answers 201 with a `Session`: `id`, `state`, `proxy_path`, the limits, `keepalive_path` and `ending`.
  - The engine reserves the runner and keeps the session funded.
  - A repeated `operation_ref` returns the same session, so a double-click opens one call.
- **Use it within 10 s.** A session its caller has not used within 10 s of the open ends `idle` (the setup deadline), keepalive or not. Send `POST {proxy_path}/session` straight after the open.
- **Keepalive is the engine's job, not the client's.**
  - While nothing is open through the proxy, the engine sends `GET {app_url}{keepalive_path}` every 10 s.
  - `keepalive_path` is the open's, else the runner's declared one. The voice runner declares `/healthz`, and `tests/unit/test_session_keepalive.py` covers exactly that.
  - Check that the returned session's `keepalive_path` is `/healthz`. `null` would mean a WebRTC call is released 30 s after the SDP exchange; pass `keepalive_path: "/healthz"` in the open to be explicit.
  - **No browser heartbeat and no server loop in aquareum.** This works on serverless hosts too.
- **Limits:**
  - `idle_timeout_s` (default 30) counts only the caller's traffic through the proxy, and does not run while the keepalive holds the session.
  - A WebRTC call sends the engine nothing after the SDP, so **`max_duration_s` is what ends a call whose caller vanished, and it is the cost ceiling.** The default is 3600; pick a product limit such as 1800 for a character call.
  - A WebSocket call through the relay is an open request: no idle ending while it is open.
- **End:** `POST /v1/sessions/{id}/close`. The engine stops funding and tells the orchestrator to stop. The orchestrator's release callback reaches the runner, which hangs up the call; the WebSocket closes 1000 `closed`.
- **When the call ends from the other side** (tab closed, peer connection dropped):
  - The runner hangs up and stops the paid session at the orchestrator itself.
  - The engine's next keepalive gets 404 `session not found` and records the session ended `interrupted`. That is the engine's name for a 404 it did not ask for, not an error in the call.
  - Close the session from the page's `pagehide` (`sendBeacon` to an instance route that calls `close`) so the normal ending is `closed`.
- **Not verified: payment of a per-second runner.**
  - Every paid test so far reserved through livepeer-gateway with a remote signer. None went through the engine.
  - The first paid engine session should confirm three things: the open reserves `live/voice-agent` on `ai1`; renewals keep a call funded past a few minutes (no `funding_stopped`); and `GET /v1/jobs/{id}/cost` matches the runner's price.
  - Ask the aquareum owner before running it (`CLAUDE.md`: no paid jobs without asking).
- **Capacity is 1.** A second caller fails `POST {proxy_path}/session` with 503 inside an already-open session: close that session at once and show "busy, try again".

## 5. Recommended shape

Server side, in `packages/api-client`, implement `startCall`/`endCall` live, keeping the mocks for `MOCK_ONLY`. These are serverless-safe: every step is one short request.

1. `startCall(character, mode: "voice")`:
   - `POST /v1/sessions` with the user's builder key: `app`, `max_duration_s`, `keepalive_path: "/healthz"`, and an `operation_ref` per call attempt;
   - `POST {proxy_path}/session` with `instructions` (the character), `voice` and `tools`;
   - store the call: id, user, session id, character;
   - return `{call_id, ice_servers}`. Keep the client secret server-side until the SDP arrives, and never hand out `proxy_path` with a key.
2. `answerCall(call_id, offer_sdp)`: `POST {proxy_path}/realtime?client_secret=<secret>` with `Content-Type: application/sdp`, then return the answer SDP. The secret lasts 60 s, so mint it in step 1 and answer promptly, or mint a fresh one here.
3. `endCall(call_id)`: `POST /v1/sessions/{id}/close`. Read the `Session` it returns for `ending` and cost.

No `keepCall` is needed: the engine keeps the session alive (§4).

Browser, in `call-screen.tsx` voice mode:
- `getUserMedia({audio: {echoCancellation: true}})`;
- an `RTCPeerConnection` with the returned `ice_servers`, one audio transceiver and the `oai-events` data channel;
- the offer goes through `answerCall`;
- show transcripts from `response.audio_transcript.delta` and `conversation.item.input_audio_transcription.completed`;
- run client tools in the instance. For example, a tool that makes a picture of the character runs the existing generation function;
- one clear "end" button, since the call is billed by the second;
- `pagehide`: `navigator.sendBeacon` to `endCall`.

Mock: `MOCK_ONLY` keeps the current mocks. Add a mock voice offering in `mock/offerings.ts`.

Mobile: the same operations. Native apps need a WebRTC library. Record in `docs/engine-requests.md`:
- **Q15:** WebRTC with the OpenAI Realtime protocol, SDP relayed through the instance.
- **Q26:** not needed for this design, since media never passes through the instance. A browser that wanted the WebSocket transport directly would still need Q26's scoped credential, because the relay authenticates with the builder key.

## 6. Network caveat (decide before shipping to users off the LAN)

WebRTC media goes directly between the client and the runner host, which is behind NAT. **No TURN server is configured** (`VOICE_ICE_SERVERS` holds STUN only), and WebRTC has been tested only from the runner's own host. A client elsewhere may connect, if the NAT allows it, or fail ICE. Options:

1. Ask the runner owner for a TURN server (`VOICE_ICE_SERVERS` JSON). It reaches clients through `/session`'s `ice_servers` with no client change.
2. Use the **WebSocket transport** through the engine's relay (`{proxy_path}/realtime`, subprotocol auth). It needs no UDP and no keepalive. The socket has to come from something that holds the builder key, so either the instance's server holds it (not serverless), or the engine gains Q26's scoped credential. The client must also capture PCM16 at 24 kHz, play back the deltas itself, and handle barge-in with `conversation.item.truncate`.

Test ICE from an off-LAN network first. Option 1 is the cheaper fix.

## 7. Before the first engine call: runner version

The query-parameter secret (§2) is on `feat/voice-agent-runner` and covered by
`test_secret_in_query_when_a_proxy_drops_authorization`, but **not yet in the
deployed image**. Until the runner owner rebuilds and redeploys it, a WebRTC
offer through the engine proxy gets 401 `missing or unknown client secret`.
The WebSocket transport (subprotocol auth) works on the deployed runner today.

## 8. Done means

- A signed-in user opens a character, starts a voice call, talks, hears the character answer in its voice and instructions, interrupts it, and ends the call.
- The engine session ends `closed` on the end button or tab close, and the cost is visible.
- `pnpm test`, `lint` and `typecheck` pass, with tests for the API-client functions (a stubbed engine session and proxy), the surface mapping and the operations.
- `MOCK_ONLY=1` still runs the whole flow on mocks.
- Screenshots of the call screen in dark, light and mobile width, reviewed against `docs/design-brief.md`.
- `docs/data-sources.md`, `docs/ui-actions.md`, `docs/engine-requests.md` (R2 done by the re-pin, Q15, Q26, the payment result) and `docs/characters.md` §9 updated.
- PR title in Conventional Commits form, for example `feat(characters): voice calls through live/voice-agent`.

## 9. Contacts and access

- **Runner, its orchestrator, TURN, capacity, LLM choice, redeploys:** the comfystream / eliteprox owner.
- **Engine sessions and payment questions:** the engine maintainer, as listed in aquareum's `docs/engine-requests.md`.
- **No secrets are needed for development against mocks.** A paid test needs the instance's normal engine keys (`.env`), never anything from this repo.
