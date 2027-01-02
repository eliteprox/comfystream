# Deploy the voice agent

Build the image and its OpenAPI document from one commit. Keep host settings and credentials outside version control.

| What | Where |
| --- | --- |
| Services | `docker-compose.voice-runner.yml`, the same on every host |
| A host's settings | `deploy/voice/<host>.env`, local copy of `deploy/examples/voice.env` |
| A host's secrets | A file on that host, mode `0600`, outside the checkout: `LIVEPEER_ORCH_SECRET`, and `VOICE_LLM_API_KEY` if the chat server asks for a key |
| Image | `comfystream-voice-runner:<commit>`, built on the host |

## 1. The document

The runner serves its own OpenAPI document, on its own domain, at the control-plane route
`GET /openapi.json` — a free GET that is never a metered inference call. No separate host
publishes documents. The exact bytes are in `website/schemas/voice-agent.openapi.json`; see
[what a runner advertises](voice-agent.md#advertise-the-openapi-document) for the address
clients reach.

## 2. Build the image

In a clean checkout of that commit, on a host that has the base: the live-runner image that the
last build record names (`base_image_id`). With `VOICE_QWEN_TTS_PATH` set, the base must have the
`qwen_tts` package, because this build does not add it.

```sh
python3 scripts/build_capability_runtime.py --role voice \
  --base-image <live-runner image> --tag "comfystream-voice-runner:$REV" \
  --record "voice-build-$REV.json"
```

The helper refuses uncommitted changes. The build installs the SDK that `pyproject.toml`
pins and fails if that SDK cannot advertise a document. Keep the record: it names the source,
base and image.

To deploy on another host, move the image there with `docker save` and `docker load`. Check that
the loaded image's ID is the record's `image_id`.

## 3. Set the host's settings

Put `REV`, the commit the image was built from, in `VOICE_REVISION` of `deploy/voice/<host>.env`
and back up the previous settings outside the checkout before step 4.

When the orchestrator is on another host:

- `VOICE_RUNNER_URL` is this host's LAN address. The orchestrator's runner grants and session
  proxy grants, which list the addresses it may call, must include that IP and port. Changing
  them restarts the orchestrator.
- Only the orchestrator may reach `VOICE_RUNNER_PORT`. Block it for everyone else: the
  orchestrator is what takes payment, and a direct caller would pay nothing.
- The runner must reach `LIVEPEER_ORCH_URL`. It registers there, and ends a paid session there
  when a call hangs up.

A WebSocket call needs nothing more: its audio goes through the orchestrator. A WebRTC call
sends audio straight to this host over UDP, so behind NAT it works only with forwarded ports or
a TURN server in `VOICE_ICE_SERVERS`.

## 4. Deploy

```sh
voice() { docker compose --env-file "deploy/voice/$HOST.env" --env-file "$SECRETS" \
  -f docker-compose.voice-runner.yml "$@"; }
voice config --quiet   # stops on a missing setting; without --quiet it prints secrets
voice up -d --wait
```

When moving the agent to another host, stop the old one first, so discovery never lists two.

## 5. Check

1. `GET /healthz` and `GET /status` answer on the runner's port.
2. The orchestrator's `/discovery` lists `live/voice-agent` with the intended price and
   capacity, and an `openapi_url` on the runner's own domain whose bytes match the sha256 in
   `website/schemas/manifest.json`.
3. A free call on the host, over WebSocket, gets a spoken reply.
4. A paid call through the orchestrator gets a spoken reply, over WebSocket, and over WebRTC
   too if this host is meant to take it.
5. After that call hangs up, the orchestrator shows the session released. If it doesn't, the
   caller keeps paying.

## Roll back

Restore the last backup of `deploy/voice/<host>.env` that worked, and repeat step 4. Its image
is still on the host, because each commit has its own tag. Remove an old image only when a newer
one has passed step 5.

To go back to another host, stop the agent here, wait until discovery no longer lists it, and
start it there.
