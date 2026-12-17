# Deploy the voice agent

One commit of this repository decides what runs: the image, the OpenAPI document that
discovery points to, and the settings of each host. Nothing is edited on a host except its
secrets file.

| What | Where |
| --- | --- |
| Services | `docker-compose.voice-runner.yml`, the same on every host |
| A host's settings | `deploy/voice/<host>.env`, committed. `example.env` explains each one |
| A host's secrets | A file on that host, mode `0600`, outside the checkout: `LIVEPEER_ORCH_SECRET`, and `VOICE_LLM_API_KEY` if the chat server asks for a key |
| Image | `comfystream-voice-runner:<commit>`, built on the host |

## 1. Publish the document

Push the commit, then tag it. The `Publish OpenAPI documents` workflow makes the release.

```sh
REV=$(git rev-parse HEAD)
git tag "openapi-$REV" && git push <remote> "openapi-$REV"
```

Wait until `voice-agent.openapi.json` downloads from that release without signing in.

## 2. Build the image

On the host, in a clean checkout of that commit. The base is the live-runner image.

```sh
python3 scripts/build_capability_runtime.py --role voice \
  --base-image <live-runner image> --tag "comfystream-voice-runner:$REV" \
  --record "voice-build-$REV.json"
```

The helper refuses uncommitted changes. The build installs the SDK that `pyproject.toml`
pins and fails if that SDK cannot advertise a document. Keep the record: it names the source,
base and image.

## 3. Set the host's settings

Put `REV` in `VOICE_REVISION` of `deploy/voice/<host>.env` and commit that. This commit comes
after the one the image was built from, and changes no code.

When the orchestrator is on another host:

- `VOICE_RUNNER_URL` is this host's LAN address, and the orchestrator's runner grants and
  session proxy grants must include it.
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
   capacity, and an `openapi_url` that ends in this commit's release.
3. A free call on the host, over WebSocket, gets a spoken reply.
4. A paid call through the orchestrator gets a spoken reply, over WebSocket, and over WebRTC
   too if this host is meant to take it.
5. After that call hangs up, the orchestrator shows the session released. If it doesn't, the
   caller keeps paying.

## Roll back

Check out the last commit of `deploy/voice/<host>.env` that worked, and repeat step 4. Its image
is still on the host, because each commit has its own tag. Remove an old image only when a newer
one has passed step 5.
