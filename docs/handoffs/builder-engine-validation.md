# Handover: validating a deployed runner against the hosted builder engine

Written 2026-12-28 for the agent deploying the Qwen3-TTS app on `eliteprd3`. It shows how to call
the **hosted builder engine** (livepeer-builder-core) so you can prove a deployed runner works with
a **paid** call before you register anything yourself. Read this before your first paid call.

---

## 1. What this is

The builder engine is the Livepeer service that discovers runners, runs paid jobs, and keeps the
books. It is already running in production. You do **not** stand one up. You point a client at it,
give it a builder credential, and call `POST /v1/jobs`. The engine finds a runner for the app you
name, pays it from your allowance, and returns the runner's answer.

Use it to validate that a runner you deployed is reachable, priced, and answers — end to end, with
real money — before you trust it.

| What | Value |
| --- | --- |
| Engine base URL | `https://engine-production-e189.up.railway.app` |
| Auth | `Authorization: Bearer <builder key>` on every call |
| Health (no auth) | `GET /readyz` → `{"ready": true, ...}` |
| Catalog (no auth) | `GET /v1/offerings` → the apps it can run right now |
| Who am I (auth) | `GET /v1/me` → your actor, tenant, permissions |
| Money (auth) | `GET /v1/allowance` → granted / spent / available USD |
| Run a job (auth, **paid**) | `POST /v1/jobs` |
| Contract reference | livepeer-builder-core `docs/contracts/rest.md` (§ Work routes) |

The engine is `role: both`, discovery is fresh, and it currently serves chat, speech (Kokoro),
whisper, ffmpeg tools, and persistent daydream apps. Confirm the app you want is in `GET /v1/offerings`
before you call it.

## 2. The credential

A builder credential is a **bearer token**. Do not hardcode it, do not commit it, do not paste it
into chat or logs. It lives in a file on this machine:

```
/home/elite/v043rc1-reprovisioned-keys/engine-prod-tokens-v043rc1.json
```

That file is a JSON **array**. Each entry has `kind`, `label`, `actor_id`, `tenant_id`,
`permissions`, and `token`. For a paid validation call you want an **`actor`** entry whose
`permissions` include `jobs.run` (and `jobs.read`, `costs.read`, `discover`). The entry labelled
`operator` (actor `operator`, tenant `default`) is the one to use: it has exactly
`["costs.read", "discover", "jobs.read", "jobs.run"]`.

Read the token out of the file at call time; never type it by hand:

```bash
# Pull the operator actor's token into an env var, without printing it.
ENGINE_TOKEN=$(python3 -c "import json;d=json.load(open('/home/elite/v043rc1-reprovisioned-keys/engine-prod-tokens-v043rc1.json'));print(next(e['token'] for e in d if e['kind']=='actor' and e['label']=='operator'))")
```

There is also a `clearinghouse-prod-tokens-v043rc1.json` beside it. Those are **admin/tenant** keys
for the payment clearinghouse. You do **not** need them to validate a runner; do not use them for
ordinary job calls.

### Money on this credential

The `operator` actor is funded. As of writing it has roughly **$29.79 available** of a $31 grant
(`GET /v1/allowance`). A single cheap validation job costs a fraction of a cent. Check the balance
before and after so you can report what the call spent:

```bash
curl -s https://engine-production-e189.up.railway.app/v1/allowance \
  -H "Authorization: Bearer $ENGINE_TOKEN"
```

## 3. First, the free checks (no money)

Run these before any paid call. They cost nothing and confirm the engine and your credential work.

```bash
ENGINE=https://engine-production-e189.up.railway.app

# 1. Is the engine up? (no auth)
curl -s $ENGINE/readyz

# 2. What can it run right now? (no auth) — find your app's exact id here
curl -s $ENGINE/v1/offerings

# 3. Does my credential work, and who am I? (auth, free)
curl -s $ENGINE/v1/me -H "Authorization: Bearer $ENGINE_TOKEN"

# 4. How much money is on it? (auth, free)
curl -s $ENGINE/v1/allowance -H "Authorization: Bearer $ENGINE_TOKEN"
```

Expect `GET /v1/me` to return `200` with your `actor_id` and `permissions`. If it returns `401`, the
token is wrong or expired — re-read it from the file. If `GET /v1/offerings` does not list the app
you deployed, the runner has not registered (or not yet been observed); fix registration first.

## 4. The paid validation call

`POST /v1/jobs` runs one job. The body names the **app** and carries the runner's own **payload**.
The engine quotes a price, checks your allowance, pays the runner, and returns its answer.

### Shape

```json
{
  "app": "<app id from GET /v1/offerings>",
  "payload": { ...the runner's request body... }
}
```

`payload` is passed through to the runner untouched — it is that runner's own API request, not the
engine's. For a ComfyStream catalog runner serving `openai.speech.v1`, the payload is the speech
request (`model`, `input`, `voice`, ...). For an ffmpeg app it is that tool's arguments. Read the
runner's own handover/OpenAPI for the exact payload.

### Example: the cheapest existing speech app (Kokoro)

This is a real, cheap, already-working app you can use to prove the whole path before your own
runner is up. It costs well under a cent.

```bash
curl -s $ENGINE/v1/jobs \
  -H "Authorization: Bearer $ENGINE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "app": "blueclaw/speech/kokoro",
        "payload": {
          "model": "kokoro",
          "input": "Hello from the validation run.",
          "voice": "alloy",
          "response_format": "wav"
        }
      }'
```

A successful call returns the runner's answer (for speech, the audio bytes or a JSON body depending
on the runner) with a `200`. The job is recorded; you can look it up afterwards.

### After the call: confirm it ran and what it cost

```bash
# List recent jobs (newest first) and find yours
curl -s "$ENGINE/v1/jobs" -H "Authorization: Bearer $ENGINE_TOKEN"

# Then, by job id:
curl -s $ENGINE/v1/jobs/<job_id>       -H "Authorization: Bearer $ENGINE_TOKEN"   # status
curl -s $ENGINE/v1/jobs/<job_id>/cost  -H "Authorization: Bearer $ENGINE_TOKEN"   # what it charged
```

`GET /v1/jobs/{id}/cost` returns the money moved. Compare `GET /v1/allowance` before and after to
see the spend. Report both in your validation note.

## 5. Validating your own deployed runner

Once your Qwen3-TTS runner is deployed and registered on the orchestrator the engine discovers from:

1. **It appears in the catalog.** `GET /v1/offerings` lists your app id with `modes`, a rate, and
   `runner_count >= 1`. If it is missing, registration has not landed — check the runner's
   registration log and the orchestrator it points at.
2. **One cheap paid call.** `POST /v1/jobs` with your app id and a minimal payload. This is the
   proof: the engine found your runner, paid it, and got an answer back.
3. **Read the cost.** `GET /v1/jobs/{id}/cost`. Record the amount.
4. **Check the allowance moved.** `GET /v1/allowance` before vs after.

If the paid call fails, the engine's error body carries a stable `code`
(`no_capacity`, `invalid_request`, `job_failed`, `quote cannot be paid...`, etc.). Match it against
`docs/contracts/rest.md` § Work routes to tell a refused request (not charged) from a failed job
(may be charged).

## 6. Rules for this credential

- **It is a real, funded production credential.** Every `POST /v1/jobs` spends real money from the
  $31 grant. Keep validation calls minimal and cheap; do not run load or loop tests against it.
- **Never commit or log the token.** Read it from the file at call time. Do not put it in a
  repository, a PR, a container image, or chat.
- **Do not use the clearinghouse admin keys** for job calls; they are a different surface.
- **Report what you spent.** Note the `GET /v1/jobs/{id}/cost` amount and the allowance delta in
  your handover back.
- If the balance runs low or a call is refused for funding, stop and ask the owner before anything
  else — do not retry in a loop.

## 7. Where the rest lives

- REST contract (every route, its permission, and error codes): livepeer-builder-core
  `docs/contracts/rest.md`.
- Engine install/operation: livepeer-builder-core `docs/guides/install.md`, `docs/guides/operations.md`.
- The runner you are deploying: this repository's `docs/` (voice-agent, deploy-catalog, and the
  Qwen3-TTS handover being written alongside this).