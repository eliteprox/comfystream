# Handoff: deploy the shared `voice-llm` and the `chat` app on eliteprd1

Status (2026-12-15): **deployed to eliteprd1 from `4ee87dec`; the 15-minute settled check is
still open.** Section 7 is the record of what was changed. There are no secrets in this file.

## 1. What ships

1. `voice-llm` moves from vLLM 0.11.0 to 0.32.0, and `voice-llm-ready` starts beside it.
2. The voice agent uses `voice-llm` on the host for its replies, with its current image
   and speech settings.
3. `voice-llm-register` offers `voice-llm` on the network as the app `chat`, at a fixed
   price per reply.

Background: "The shared LLM" in `docs/voice-agent.md`.

## 2. The host before this change

- Compose project `comfystream` runs from `/home/elite/repos/comfystream`, at `53c374ae`.
  That checkout is never edited or switched. This branch goes in its own folder.
- The voice agent runs the image tagged `pre-qwen4`, **not `latest`**. It also needs two
  files that are not in git: `docker-compose.voice-production.yml` and
  `voice-network-runtime/`.
- There is no `.env`. The orchestrator secret, and perhaps other settings, were typed in a shell.
- The orchestrator (node v1.0.10) belongs to a Portainer stack. Nothing here changes it.

## 3. Rules

- Plain `docker inspect`, plain `docker compose config` and process lists print the
  orchestrator secret. Use only the forms below.
- Always name the services, and never use `--remove-orphans`: the live runner and the
  voice agent share this Compose project.
- Stop at the first failed check and roll back. Roll back in the order 3, 2, 1: undoing
  step 1 first leaves the voice agent asking for a model name that is gone.
- Run every block as `elite`, who owns the checkout. Run each block as **one** command, with
  this setup block in front of it: nothing carries over between commands. A failed check
  ends the block before it changes anything.

`SHA` is the commit you were given.

```bash
set -euo pipefail
SHA=<commit>
OLD=/home/elite/repos/comfystream
NEW=/home/elite/repos/comfystream-voice-llm
REC=/home/elite/deploys/voice-llm-chat        # backups, small override files and the record
STEP1="docker compose -p comfystream -f $NEW/docker-compose.voice-runner.yml"
STEP2="docker compose -p comfystream -f $OLD/docker-compose.voice-runner.yml -f $OLD/docker-compose.voice-production.yml -f $REC/keep-current.yml"
state() { docker inspect -f '{{.Name}} image={{.Image}} started={{.State.StartedAt}} restarts={{.RestartCount}} files={{index .Config.Labels "com.docker.compose.project.config_files"}}' $(docker ps -aq --filter name=voice --filter name=live-runner --filter name=livepeer-orch); nvidia-smi --query-gpu=name,memory.used --format=csv,noheader; }
orch_secret() { docker inspect -f '{{range .Config.Cmd}}{{println .}}{{end}}' voice-runner-comfystream | sed -n 's/^--orchSecret=//p'; }
listing() { curl -sf https://ai1.eliteencoder.net:8936/discovery; }
apps() { python3 -c "import json,sys; print(*sorted(r['app'] for o in json.load(sys.stdin) for r in o['runners']), sep='\n')"; }
```

## 4. Steps

### 0. Back up and record

```bash
test "$(git -C $OLD rev-parse --short=8 HEAD)" = 53c374ae
test -z "$(git -C $OLD status --short --untracked-files=no)"
git init -q $NEW
git -C $NEW fetch -q --depth 1 https://github.com/eliteprox/comfystream.git $SHA
git -C $NEW checkout -q --detach $SHA && git -C $NEW rev-parse HEAD
umask 077; mkdir -p $REC
cp -pr $OLD/docker-compose.voice-production.yml $OLD/voice-network-runtime $OLD/docs/handoffs $REC/
state | tee $REC/before.txt
listing > $REC/discovery-before.json; apps < $REC/discovery-before.json
```

### 1. Update voice-llm

Voice calls use another model today, so this should not interrupt them. First, checks that
change nothing:

```bash
export LIVEPEER_ORCH_SECRET=unused-in-step-1   # Compose wants a value; these two services don't use it
$STEP1 config --quiet
docker inspect -f '{{range .Mounts}}{{.Source}} {{end}}{{range .HostConfig.DeviceRequests}}{{.DeviceIDs}}{{end}}' voice-llm
$STEP1 config --format json | python3 -c "import json,sys; s=json.load(sys.stdin)['services']['voice-llm']; print(*[v['source'] for v in s['volumes']], [d['device_ids'] for d in s['deploy']['resources']['reservations']['devices']])"
echo "requests since 10 December: $(docker logs --since 2026-12-10T00:00:00Z voice-llm 2>&1 | grep -c 'POST /v1/' || true)"
```

Stop if the two lines name a different model folder or GPU. Stop too if there were requests
since 10 December: something other than the voice agent uses this server, and its model name
is about to change. Then:

```bash
export LIVEPEER_ORCH_SECRET=unused-in-step-1
$STEP1 pull voice-llm voice-llm-ready
$STEP1 up -d --no-deps --no-build voice-llm voice-llm-ready
timeout 1200 bash -c 'until curl -sf http://127.0.0.1:18201/healthz; do sleep 10; done'
state
```

Stop if `voice-llm` uses more than 10,042 MiB (what it uses today: the other apps on that
GPU need the rest), or is not ready in 20 minutes.

Rollback:

```bash
docker rm -f voice-llm-ready
export LIVEPEER_ORCH_SECRET=unused-in-step-1
docker compose -p comfystream -f $OLD/docker-compose.voice-runner.yml up -d --no-deps --no-build voice-llm
```

### 2. Point the voice agent at voice-llm

`keep-current.yml` holds what must stay as it is, and `local-llm.yml` the change. This block
compares the result with the running container and changes nothing:

```bash
umask 077
trap 'rm -f $REC/running.json $REC/new.json' EXIT                # they hold the secret
test -e $REC/keep-current.yml || cat > $REC/keep-current.yml <<'Y'
services:
  comfystream-voice-runner:
    image: comfystream-voice-runner:pre-qwen4
Y
cat > $REC/local-llm.yml <<'Y'
services:
  comfystream-voice-runner:
    environment:
      VOICE_LLM_URL: http://127.0.0.1:8000/v1
      VOICE_LLM_MODEL: qwen2.5-7b-instruct
      VOICE_LLM_API_KEY: ""
Y
test "$(docker image inspect -f '{{.Id}}' comfystream-voice-runner:pre-qwen4)" = "$(docker inspect -f '{{.Image}}' voice-runner-comfystream)"
LIVEPEER_ORCH_SECRET="$(orch_secret)"; test -n "$LIVEPEER_ORCH_SECRET"; export LIVEPEER_ORCH_SECRET
docker inspect voice-runner-comfystream > $REC/running.json
$STEP2 -f $REC/local-llm.yml config --format json > $REC/new.json
python3 $NEW/scripts/compare_voice_settings.py $REC/running.json $REC/new.json
```

An unexpected name is a setting someone typed in a shell. Keep its current value, without
printing it, and run the block again:

- an environment setting: add it to `keep-current.yml`, under `environment`
- a `--flag`: export the variable the Compose file uses for it, here and in the next block
- a `mount`: stop and ask the owner

When nothing is unexpected and no voice call is open, recreate it. Voice calls stop until
the agent is listed again.

```bash
LIVEPEER_ORCH_SECRET="$(orch_secret)"; test -n "$LIVEPEER_ORCH_SECRET"; export LIVEPEER_ORCH_SECRET
$STEP2 -f $REC/local-llm.yml up -d --no-deps --no-build comfystream-voice-runner
state
```

Stop if the image ID differs from `before.txt`, or `live/voice-agent` is not listed in 10
minutes with `qwen2.5-7b-instruct` as its `llm`.

Rollback: the same block without `-f $REC/local-llm.yml`. Leave the tunnel on port 18996
running.

### 3. Offer chat

```bash
LIVEPEER_ORCH_SECRET="$(orch_secret)"; test -n "$LIVEPEER_ORCH_SECRET"; export LIVEPEER_ORCH_SECRET
$STEP1 up -d --no-deps --no-build voice-llm-register
timeout 300 bash -c 'until docker logs voice-llm-register 2>&1 | grep "offered on the network"; do sleep 5; done'
sleep 15; listing > $REC/discovery-after.json
diff <(apps < $REC/discovery-before.json) <(apps < $REC/discovery-after.json) || true   # only "> chat"
python3 -c "import json,sys; print(*[r['price_info'] for o in json.load(sys.stdin) for r in o['runners'] if r['app']=='chat'])" < $REC/discovery-after.json
state | tee $REC/after.txt
```

Stop if `chat` is not listed at 0.00012 USD with unit `fixed`, or any app in
`discovery-before.json` is missing.

Rollback: `docker stop voice-llm-register`. `chat` disappears at once.

If that container crashes instead of being stopped, Docker starts it again. The orchestrator
refuses it until the old entry expires, so it logs `invalid runner credential` for about a
minute and `chat` is missing for about 20 seconds. The same message for longer than two
minutes means the secret is wrong.

## 5. Tests on the host

All of these are free. Run no paid job.

1. **Real replies.** Send a chat to `http://127.0.0.1:8000/v1/chat/completions` with model
   `qwen2.5-7b-instruct`, then one that offers a tool. Expect a reply and a tool call.
2. **Hide and return.** `docker stop voice-llm-ready`: `chat` leaves the listing. Start it
   again: `chat` returns once its self-test passes.
3. **Orchestrator restart.** When every app shows `capacity_used` 0, restart the
   `livepeer-orch` container through the Portainer API. That is a container restart: no
   redeploy and no image pull. Portainer here has no container routes of its own; use its
   Docker proxy, `POST /endpoints/<id>/docker/containers/<container>/restart`. Its image ID must not change, and every app must return by
   name without touching a runner. Record how long it takes.
4. **Settled.** After 15 minutes no container has restarted, and GPU memory is unchanged.

A spoken call and the first paid chat are the owner's to run.

## 6. Afterwards

`docker-compose.voice-production.yml`, `voice-network-runtime/`, `keep-current.yml` and
`local-llm.yml` belong in git, once checked for secrets: the live voice agent depends on
them. Until they are, a plain `docker compose up` in `/home/elite/repos/comfystream` would
swap the voice agent's image and undo step 1.

## 7. Record of changes

Deployed on 2026-12-15 by Systems Engineer 1, from `4ee87dec`. "Listing" is the
orchestrator's public `/discovery`, also watched from outside every 10 seconds.

| Step | Time (UTC) | Before | After | Checks |
| --- | --- | --- | --- | --- |
| 0. Back up | 05:36 | Checkout at `53c374ae`, no tracked changes | Backups in the record folder; `4ee87dec` in its own folder | Fetched by exact commit |
| 1. `voice-llm` | 05:41:55 | vLLM 0.11.0, image `ee2917e260bb`, up since 27 Nov | vLLM 0.32.0, image `bd8a5d7a8774`; `voice-llm-ready` added | Same model folder and GPU; no requests since 10 Dec; ready; 8,108 MiB (limit 10,042) |
| 2. Voice agent | 05:44:13 | Image `8db6c10ec9a3`, replies from `Qwen4-35B-A3B` | Same image, replies from `qwen2.5-7b-instruct` | Only the LLM settings changed; no call open; back on the listing in about 30 s |
| 3. `chat` | 05:44:56 | Not offered, 21 apps listed | 0.00012 USD, unit `fixed`, capacity 4, 22 apps listed | Only `chat` was added |

| Test | Time (UTC) | Result |
| --- | --- | --- |
| Real replies | by 05:45:43 | Passed: a chat reply and a tool call |
| Hide and return | 05:45:55 to 05:46:15 | Passed: `chat` left the listing and returned, the other 21 stayed |
| Orchestrator restart | 05:47:15 | Passed: image unchanged (`b13bc6179509`), all 22 apps back by 05:47:37 |
| Settled | 05:47:37 to 06:35:45 | **Not confirmed.** The listing held all 22 apps, but restart counts and GPU memory on the host were not read |

Differences from the runbook: step 1 ran in the background because of the image download,
and the tool call was sent twice because the first request was malformed.

Afterwards the owner made a spoken call on the new model, and it worked. Two paid chats
through the network, at 06:38, were answered in under 3 seconds and charged 0.00012 USD each.
