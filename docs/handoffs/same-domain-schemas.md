# Handoff: same-domain OpenAPI schemas served by the runners

Status (2026-12-30): **implemented, tested, browser-checked. Uncommitted on the
local branch `feat/same-domain-schemas` for human review. Nothing pushed.**
Phase 1 of the ComfyStream ecosystem build plan. No secrets are in this file.

---

## 1. What this changes

Each capability's OpenAPI document is now served by **its own runner, on the
runner's own domain**, at a control-plane route. The site ships the exact bytes
and records each document's control path and sha256 in
`website/schemas/manifest.json`. The retired host
`openapi.edge.eliteencoder.net` and the `openapi-*` release tags are gone from
site content, site-adjacent scripts, the deployment renderer and the docs. No
file in this change contains private infrastructure details; the docs use
`<orchestrator-domain>` placeholders only.

| Capability                        | Control-plane route on its runner      | App                |
| --------------------------------- | -------------------------------------- | ------------------ |
| ACE-Step/Ace-Step1.5              | `GET /catalog/ace-music/openapi.json`  | `music`            |
| ZhengPeng7/BiRefNet               | `GET /catalog/birefnet/openapi.json`   | `image-edit`       |
| black-forest-labs/FLUX.2-klein-4B | `GET /catalog/flux-image/openapi.json` | `text-to-image`    |
| stabilityai/TripoSR               | `GET /catalog/triposr/openapi.json`    | `image-to-3d`      |
| openai/whisper-large-v3-turbo     | `GET /catalog/whisper/openapi.json`    | `transcription`    |
| voice-agent                       | `GET /openapi.json`                    | `live/voice-agent` |

The catalog runner also keeps `GET /openapi.json` (all apps in one document).
Advertised addresses for clients on the network are the orchestrator-proxied
forms: `https://<orchestrator-domain>/apps/<app>/app/catalog/<name>/openapi.json`
and `https://<orchestrator-domain>/apps/live/voice-agent/app/openapi.json`
(the `servers` block in every document already templates `{app_url}` that way).

## 2. The free-vs-paid question, answered

**Question:** can a runner's control/management path serve the static OpenAPI
document for free, or does every request through the control URL incur a
metered call?

**Answer: on the runner's own control surface, the schema route is free.** The
runners register only the inference paths with the orchestrator; the schema
route is an ordinary aiohttp GET handler that returns pre-computed bytes with no
model execution, no GPU reservation and no session work:

- `src/comfystream/server/catalog_runner.py:429-440` — `app_openapi(name)`
  pre-computes `document_bytes(documents[name])` once at mount; the handler
  returns it. Route added at line 440 (`GET /catalog/{name}/openapi.json`),
  combined document at lines 442-457.
- `src/comfystream/server/voice_runner.py:715-722,775` — `_handle_openapi`
  returns `document_bytes(voice_document(engines.tts.voices()))`; route added at
  line 775 (`GET /openapi.json`).
- Neither route touches the capability client: verified by driving both real
  apps over HTTP with a fake client whose `execute` raises if called (§6).
- Registration (`mount` in `catalog_runner.py`, `register_runner` in
  `capability_client.py`) advertises the inference endpoints and the
  `openapi_url` string (`openapi_link`, `src/comfystream/openapi/common.py:47`);
  the schema route itself is never registered as a metered endpoint.

**Caveat (recorded, not a blocker):** through the orchestrator's _app proxy_
(`livepeer/node` `orchestrator/http.go:77-80`, `proxySingleShot`/`proxySession`)
a request to an app path reserves a session and, for a paid single-shot app,
goes through `proxyPaidSingleShot` (`orchestrator/payment.go:130`): it challenges
for `Livepeer-Payment`/`Livepeer-Segment` headers or charges per request. The
node has no free-exempt path list for app-proxy GETs. So the _free_ guarantee
holds for direct access on the runner's own domain/loopback — which is what the
site advertises and what an on-host client uses — while a document fetch relayed
through the orchestrator's app proxy is accounted like any other request that
proxy forwards for the app, even though the runner runs no model for it. An
operator who needs the relayed fetch to cost nothing can serve it from the
runner's loopback port directly on the host (documented in `docs/voice-agent.md`,
"Advertise the OpenAPI document"). Discovery itself only carries the
`openapi_url` string; the node never fetches it (node commit 7322cae,
"Advertise runner OpenAPI URLs in discovery").

**Design decision this phase makes:** because no pre-existing exempt control
route exists, the schema-serving route added here _is_ the control-plane route,
a non-metered GET on the runner's own control surface.

## 3. Byte-exactness

One serializer, `src/comfystream/openapi/canonical.py` (`document_bytes`:
`json.dumps(indent=2, ensure_ascii=False, sort_keys=True)` + trailing newline),
used by both runners, `scripts/write_schemas.py` (which rewrites
`website/schemas/*.openapi.json` and `manifest.json` from the runner code) and
the checks. `scripts/release_manifest.py` now delegates to the same manifest
builder, so the manifest can never drift from the files.

The site's `manifest.json` no longer carries absolute release-download URLs;
each model maps to its runner's `openapi_path` plus the sha256 of the exact
bytes, with a `serving` note explaining how to resolve the path against the
app's control URL (discovery's `url` field). The site is static, so the
deployment-parameterized origin lives in the runner's deployment files
(`render_catalog_deployment.py --public-url`) and `VOICE_OPENAPI_URL`, not in
the site.

**Deviation found and fixed:** the shipped `birefnet.openapi.json` was stale —
it described `POST /v1/image-transformations`, while the catalog code and the
current `routes.js` serve `POST /v1/images/edits` (multipart, OpenAI images
shape; see the birefnet schema update in commit `dc0152b5` lineage). The
regenerated document and `routes.js` now match the runner exactly; its digest
changed accordingly (`17ef643f…`). The other five documents' digests are
unchanged from the pinned release.

The five `website/downloads/*.zip` bundles were rebuilt
(`scripts/build_workflow_bundles.py`) because `pipelines/*/snapshot.yaml` moved
after the original bundles were built; the hub check verifies archive contents
against `pipelines/` on disk, and they now match.

### Migration note: `manifest_version` 2

The manifest's shape changed in this phase, and `website/schemas/manifest.json`
now carries an in-band `"manifest_version": 2` so a client can tell the shape
without guessing. Version 1 (the retired shape) had a top-level `revision` and
per-model absolute `openapi_url` release-download links. Version 2 replaces
both with, per model, `app` (the registered app it belongs to), `openapi_path`
(the control-plane route on that runner's own domain) and `sha256` of the exact
bytes; the top-level `revision` is gone. Clients parsing the old shape must
read the new fields: resolve `openapi_path` against the app's control URL
(which discovery reports as the app's `url`) instead of fetching an absolute
release URL. The digest values are unchanged except birefnet, re-pinned for
the corrected `images/edits` route (`99b73d65…` -> `17ef643f…`, §3).
`scripts/write_schemas.py` generates the version field;
`scripts/check_developer_hub.py` refuses a manifest that is not version 2.

## 4. What the site advertises now

- `website/schemas/manifest.json`: per model — `app`, `openapi_path`
  (control-plane route on the runner's own domain), `sha256` of the exact
  bytes; plus the `serving` note and the in-band `"manifest_version": 2`
  (migration note in §3).
- `website/hub.js`: the inspector shows "Served by the runner at
  `<openapi_path>` (free control-plane GET, same domain as the capability)."
  per selected app, from the same control-path table; the "Original release"
  link to the retired `openapi-*` tag is removed.
- `website/index.html`: `#served` status line replaces the release link.
- `website/routes.js`: birefnet route corrected to `POST /v1/images/edits`.
- Zero references to `openapi.edge.eliteencoder.net`, `runner-openapi`,
  `platformctl` or `openapi-*` release tags remain in `website/`, `scripts/`,
  `src/`, `docs/`, `test/` (verified by grep; the only surviving
  `eliteencoder` mentions are pre-existing unrelated handoff notes and a
  deployment test's negative regex).

## 5. Scripts and docs updated

| File                                                                                            | Change                                                                                                                                                                          |
| ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/comfystream/openapi/canonical.py` (new)                                                    | the one document serializer + digest                                                                                                                                            |
| `scripts/write_schemas.py` (new)                                                                | regenerates `website/schemas/` + `manifest.json` from runner code; enforces one model per document and the size limit                                                           |
| `scripts/release_manifest.py`                                                                   | delegates to `write_schemas.manifest()`                                                                                                                                         |
| `scripts/render_catalog_deployment.py`                                                          | `--public-url` (required https origin); renders `openapi_url = <base>/catalog/<app>/openapi.json`; retired `DOCUMENTS` host constant                                            |
| `scripts/check_developer_hub.py`                                                                | additionally asserts each shipped document's digest is in the manifest, the manifest covers every shipped document, and the page names the manifest's control path for each app |
| `docs/deploy-catalog.md`                                                                        | step 1 is now "The documents" (served by the runner); render step uses `--public-url`                                                                                           |
| `docs/voice-agent.md`                                                                           | "Advertise the OpenAPI document" rewritten for control-path serving, incl. the free-vs-paid caveat (§2)                                                                         |
| `docs/deploy-voice-agent.md`, `docs/capability-platform.md`, `docs/developer-release.md`        | same-domain serving wording; release-asset wording removed                                                                                                                      |
| `test/test_catalog_deployment.py`, `test/test_catalog_openapi.py`, `test/test_voice_openapi.py` | updated for the renderer's `--public-url`, canonical bytes and control paths                                                                                                    |

## 6. Verification evidence

Digest verification (all three ways must agree: generated document, file the
site ships, bytes the real runner route answers with):

- Generated vs shipped vs manifest: all six documents `True`
  (`scripts/write_schemas.py` run; digests recomputed independently).
- Live HTTP against the real `create_app` (catalog, fake client) and the real
  `build_app` (voice, fake engines), with fake inference that raises if called:
  every route returned 200 and bytes **byte-identical** to the shipped files
  and matching the manifest digest:

| Route                              | status | bytes == shipped == manifest |
| ---------------------------------- | ------ | ---------------------------- |
| `/catalog/ace-music/openapi.json`  | 200    | yes (`d10ddd1e…`)            |
| `/catalog/birefnet/openapi.json`   | 200    | yes (`17ef643f…`)            |
| `/catalog/flux-image/openapi.json` | 200    | yes (`a9955eb3…`)            |
| `/catalog/triposr/openapi.json`    | 200    | yes (`291867bb…`)            |
| `/catalog/whisper/openapi.json`    | 200    | yes (`5c4fd55f…`)            |
| `/openapi.json` (combined)         | 200    | 6 paths                      |
| voice `/openapi.json`              | 200    | yes (`a10929af…`)            |

- `scripts/release_manifest.py website/schemas` exits 0.

Test subset (`pytest --confcutdir=test`, the CI invocation):
`test_catalog_runner.py test_capability_client.py test_catalog_openapi.py
test_voice_openapi.py test_catalog_deployment.py test_voice_deployment.py
test_deployment_config.py test_voice_runner.py` — **170 passed**.

Developer hub check: `uv run --no-project --with playwright --with pyyaml
python scripts/check_developer_hub.py` — **exit 0, "Developer hub checks
passed"**, including the 390px and 1440px overflow assertions, VRAM figures vs
`pipelines/index.yaml`, bundle-ZIP contents vs manifests, route inspection for
every schema, digest/served assertions, and no page errors.

## 7. Follow-ups for the reviewer (deliberately out of scope here)

- `docker-compose.voice-runner.yml:154` and `deploy/examples/voice.env:8-9`
  still build `VOICE_OPENAPI_URL` from the retired
  `${VOICE_OPENAPI_BASE}/runners/comfystream/${VOICE_REVISION}` pattern. The
  runner reads `VOICE_OPENAPI_URL` directly (`voice_runner.py:801-802`), so the
  fix is a one-line change in each file to pass the same-domain URL through,
  but `deploy/` is outside this phase's allowed scope and was left untouched.
- A paid-app document fetch relayed through the orchestrator's app proxy is
  accounted (§2 caveat); if the owner wants relayed fetches free too, that is
  an upstream `livepeer/node` change (a free-exempt path list), not something
  this repo can do alone.
- The old `openapi-*` release tags and the runner-openapi Hickory project can
  be retired once operators have moved; nothing in this repo references them.
