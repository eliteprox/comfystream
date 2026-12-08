# Handoff: a voice-call client for `live/voice-agent` in aquareum/livepeer

For the agent who will build voice calls into
[aquareum/livepeer](https://github.com/aquareum/livepeer) (surveyed at `9a691da`,
8 December 2026) on top of the ComfyStream voice runner. Read this whole file,
then `docs/voice-agent.md` in this repo (the runner's protocol reference), then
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
| Protocol reference | `docs/voice-agent.md` (routes, events, transports, keepalive) |
| Working reference client | `eliteprox/comfystream-voice-ui` (private; ask the owner for access): FastAPI backend that reserves the session and relays SDP, plus a browser page with WebRTC, client tools, transcripts and barge-in |
| Live runner | Orchestrator `https://ai1.eliteencoder.net:8936`, which is **already in aquareum's `deploy/config/discovery.toml`**. App `live/voice-agent`, capacity 1, RTX 3090 Ti, priced per second (about $0.000001 an hour) |

Verified on 8 December 2026:
- The deployed image matches the pushed branch file for file, and the 28 runner tests pass.
- **Paid WebSocket call:** reserve through the signer, then `POST {app_url}/session`, then a WebSocket on `{app_url}/realtime`. Spoken audio in, then STT, a `get_weather` tool call, the tool result, and a spoken answer. 5.4 s from reservation to the last reply, then released.
- **CORS through a paid `app_url`:** preflights for `/session` and `/realtime` answered 204 with `Access-Control-Allow-Origin: *`, and `POST /session` and `GET /healthz` work cross-origin. The orchestrator's certificate is a valid Let's Encrypt one.
- A **paid WebRTC call** (browser, tools, about 46 s of speech, keepalive release) was verified on 1–2 December from a browser on the runner's LAN.

## 2. The runner's surface (what the client calls)

Every call goes to the session's `app_url`. The orchestrator adds the session
token itself, so a call needs no token of yours. **`app_url` is therefore a
bearer capability for that paid session: keep it server-side** unless you
decide otherwise (§5).

| Call | Use |
| --- | --- |
| `POST {app_url}/session` | Body: any `session.update` fields (`instructions`, `voice`, `tools`, `tool_choice`, `turn_detection`, `temperature`). Returns the `realtime.session` object plus `client_secret {value, expires_at}` and `ice_servers`. The secret is single-use, lasts 60 s, and is bound to this session. 503 when the runner is busy. |
| `POST {app_url}/realtime` | WebRTC. `Content-Type: application/sdp`, `Authorization: Bearer <secret>`, body is the offer. 201 with the answer SDP. Events flow on the `oai-events` data channel. |
| `GET {app_url}/realtime` (upgrade) | WebSocket. Auth is `Authorization: Bearer <secret>` or, from a browser, the subprotocol `openai-insecure-api-key.<secret>`. Audio is base64 PCM16 at 24 kHz mono, both ways. |
| `GET {app_url}/healthz` | Keepalive (§4). Also advertised as `"keepalive": "/healthz"` in the runner's metadata. |
| `DELETE {app_url}/realtime/{session}` | Hang up. Not allowed by the CORS preflight, so call it from a server or just close the peer connection or socket. |

Events are OpenAI's (the list is in `docs/voice-agent.md`). Tools run **on the
client**: read `function_call` items in `response.done`, send
`conversation.item.create {type: "function_call_output", call_id, output}`, then
`response.create`.

Gaps compared with OpenAI:
- `semantic_vad` is not supported.
- The `model` field is ignored: the runner has one LLM.
- `response.done` carries no token usage.
- Audio formats are `pcm16` only.

## 3. Where it fits in aquareum (from its code)

- **The client never talks to the network directly.** The app reaches the engine (livepeer-builder-core) over REST with the user's builder key, held server-side in the sealed session cookie. The engine does discovery, payment and failover. No key or token may reach a browser or phone (`CLAUDE.md`, the Data section).
- **Engine sessions are not built.** `POST /v1/sessions` answers 501 (R2, ISS-27 in `docs/engine-requests.md`). Live sessions and character calls are mocked: `startLiveSession`, `stopLiveSession`, `startCall`, `endCall` (`packages/api-client/src/data-sources.ts`, `index.ts` around line 1262). No `RTCPeerConnection` or `WebSocket` code exists in the repo.
- **The stopgap pattern to copy:** `packages/api-client/src/generation/session.ts` (`docs/generation.md` §17).
  - A paid `POST /v1/jobs` to a persistent app opens a session, and the job's stored result carries `app_url` and `control_url`.
  - The instance's server then calls `app_url` itself, and `POST {control_url}/stop` ends the session.
  - `callable()` only allows https URLs on a named host, which `ai1.eliteencoder.net` satisfies.
- **Where voice goes in the product:** Characters → Call, voice mode.
  - Route `/characters/[slug]/call` (`docs/route-map.md`), screen `packages/user-app/src/characters/call-screen.tsx` (mock UI). `CharacterCall` already has `mode: "voice" | "video"` (`packages/api-client/src/types.ts`).
  - `docs/characters.md` §9 and `docs/memory.md` say a character has no voice yet. A character's description becomes the session's `instructions`, and its voice becomes the `voice` (pick from the runner's `GET /status` voices).
- **Placement:** `packages/config/src/surfaces.ts` puts `live/voice-agent` (persistent) on `realtime-session`, surface `live`. Studio mediums filter it out because it is not single-shot. Runner `metadata` (`protocol`, `transports`, `keepalive`) is not read anywhere; publishing that is R1. Add a rule or an operator override so it lands on `characters`, with tests in `surfaces.test.ts`, and a `KNOWN` entry in `lib/capability-menu.ts`.
- **API and mobile:**
  - Every UI action is an API-client function plus an operation in `apps/web/lib/public-api/operations.ts`.
  - Run `corepack pnpm mobile:generate`, which regenerates `docs/mobile/openapi.json`, Swift and Kotlin. CI fails if they are stale.
  - Keep `docs/data-sources.md` and `docs/ui-actions.md` current.

## 4. Session lifetime and money (the part that is easy to get wrong)

- The orchestrator (livepeer/node ≥ v1.0.9) **releases a persistent session 30 s after the last request through its proxy ends**.
  - **WebSocket call:** the open socket is a request, so the call holds the session by itself.
  - **WebRTC call:** media goes peer to peer, so whoever holds the session must send `GET {app_url}/healthz` **at least every 30 s, 20 s recommended,** for as long as the call lasts.
  - When the keepalives stop, the orchestrator releases the session (`idle_timeout`) and the runner hangs up.
- When a call ends (peer closed, socket closed, or `DELETE`), the runner frees its slot and stops the paid session itself (best-effort). Still `POST {control_url}/stop` from the server when the user ends the call.
- **Serverless-friendly keepalive.** On Vercel a function can't run a 20 s loop (`docs/database.md` §8.2). Have the **browser** call an instance action every 20 s that forwards `GET {app_url}/healthz`, checking the call belongs to the signed-in user. If the tab dies, keepalives stop and billing stops within about 30 s. This replaces the mobile plan's "heartbeat timeout" note with something the orchestrator already enforces.
- **Unverified: the engine as payer.** Every paid test so far reserved the session with livepeer-gateway against a remote signer, which keeps paying while the session lives. Nobody has yet checked whether the engine's paid `POST /v1/jobs` to `live/voice-agent`:
  1. opens the session;
  2. pays a per-second runner for the length of a call, not once;
  3. leaves a session that stays up past about 70 s. R12 records the control center's fal sessions ending at about 70 s; that limit is in their runners, not in livepeer/node, but confirm it here.

  These checks are the **first paid test**. Ask the owner before running it (aquareum `CLAUDE.md`: no paid jobs without asking). If the engine pays once, file it in `docs/engine-requests.md` under R2.
- Capacity is 1. A second caller gets 503 from `/session`. Show "busy, try again" rather than an error.

## 5. Recommended shape

Server side, in `packages/api-client`, a server-only `src/live/voice-call.ts` modelled on `generation/session.ts`:

1. `startCall(character, mode: "voice")`:
   - open the session with the user's builder key (paid job to `live/voice-agent`);
   - check `app_url` and `control_url` with `callable()`;
   - `POST {app_url}/session` with `instructions` (character), `voice` and `tools`;
   - store the call: id, user, `app_url`, `control_url`, started time;
   - return `{call_id, client_secret, expires_at, ice_servers}`, and **not** `app_url`.
2. `answerCall(call_id, offer_sdp)`: relay to `POST {app_url}/realtime` with the secret and return the answer SDP. It is one short HTTP request, so it works on serverless.
3. `keepCall(call_id)`: `GET {app_url}/healthz`. The browser calls it every 20 s.
4. `endCall(call_id)`: `DELETE {app_url}/realtime/{session}`, then `POST {control_url}/stop`.

Browser, in `call-screen.tsx` voice mode:
- `getUserMedia({audio: {echoCancellation: true}})`;
- an `RTCPeerConnection` with the returned `ice_servers`, one audio transceiver and the `oai-events` data channel;
- the offer goes through `answerCall`;
- show transcripts from `response.audio_transcript.delta` and `conversation.item.input_audio_transcription.completed`;
- run client tools in the instance. For example, a tool that makes a picture of the character runs the existing generation function, so the call can use the instance's own actions;
- one clear "end" button, since the call is billed by the second;
- `pagehide`: `navigator.sendBeacon` to `endCall`.

Mock: `MOCK_ONLY` keeps the current mocks. Add a mock voice offering in `mock/offerings.ts`.

Mobile: the same four operations. The native apps need a WebRTC library (Q15, now answerable: **WebRTC, the OpenAI Realtime protocol, and a per-call ephemeral secret**). The `client_secret` is the session-scoped credential Q26 asks the engine for: for this app the runner already issues it. Record both answers in `docs/engine-requests.md`.

## 6. Network caveat (decide before shipping to users off the LAN)

WebRTC media needs UDP between the client and the runner host, which is behind NAT. **No TURN server is configured** (`VOICE_ICE_SERVERS` holds STUN only), and WebRTC has only been tested from a browser on the runner's LAN. A browser elsewhere may connect, if the NAT allows it, or fail ICE. Options:

1. Ask the runner owner for a TURN server (`VOICE_ICE_SERVERS` JSON). It reaches clients through `/session`'s `ice_servers` with no client change.
2. Use the **WebSocket transport** from the browser directly to `{app_url}/realtime` with the `openai-insecure-api-key.<secret>` subprotocol. It needs no UDP and holds the session by itself, so no keepalive. It does expose `app_url` to the browser, and the client must capture PCM16 at 24 kHz and play back the deltas itself (an AudioWorklet), handling barge-in with `conversation.item.truncate`.

Test ICE from an off-LAN network first. Keep option 2 as the fallback.

## 7. Done means

- A signed-in user opens a character, starts a voice call, talks, hears the character answer in its voice and instructions, interrupts it, and ends the call.
- The session ends at the orchestrator within 30 s of hanging up or closing the tab.
- `pnpm test`, `lint` and `typecheck` pass, with tests for the API-client functions (stubbed `app_url`), the surface mapping and the operation.
- `MOCK_ONLY=1` still runs the whole flow on mocks.
- Screenshots of the call screen in dark, light and mobile width, reviewed against `docs/design-brief.md`.
- `docs/data-sources.md`, `docs/ui-actions.md`, `docs/engine-requests.md` (R2, Q15, Q26, the engine-as-payer result) and `docs/characters.md` §9 updated.
- PR title in Conventional Commits form, for example `feat(characters): voice calls through live/voice-agent`.

## 8. Contacts and access

- **Runner, its orchestrator, TURN, capacity, LLM choice:** the comfystream / eliteprox owner.
- **Engine sessions (R2) and payment questions:** the engine maintainer, as listed in aquareum's `docs/engine-requests.md`.
- **No secrets are needed for development against mocks.** A paid test needs the instance's normal engine keys (`.env`), never anything from this repo.
