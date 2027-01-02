# ComfyStream developer release

Proposed owner is the tech lead. Approval, schedule, and hosting are unconfirmed.

## Scope and sequence

Snapshot of eliteprox/comfystream from main d4b997e through runner-deploy b372d09. Stream Pack 6a305c4 matches the runtime pin. Gateway review uses NE-Build-Track/inference-gateway 375fa58. The site is a static preview. Runner registration, network admission and DNS changes are independent release decisions.

| Task | Reviews in order | Acceptance and proposed verification |
|---|---|---|
| R1 | #40 → #41 → #42 → #39 | A1. Install on a clean host. Run test_realtime, test_live_runner_lifecycle, test_ffmpeg_tools, test_capability_client and test_catalog_runner under test/. Confirm busy state survives competing sessions and FFmpeg produces a playable fixture. |
| R2 | #39 → #43 | A2. On a single GPU run A, A, B, A. Record load times and memory, confirm warm reuse, idle eviction and clean reload. Fail a model and verify capacity recovery and a server error. Run test_catalog_runner. |
| R3 | #39 → #44 → #45 | A3. Run test_pipelines and rebuild each manifest in isolation. Reject changed asset digests and unsupported GPU profiles. |
| R4 | #45 → #46 → #47 → #48 | A4. Run test_voice_agent, test_voice_openai_sdk, test_voice_openapi and test_catalog_openapi. Verify cancellation and playback IDs across two replies. |
| R5 | #43 and #48 → #49 | A5. Run test_catalog_deployment and test_voice_deployment. Validate all generated documents with the OpenAPI workflow. Check each advertised URL against the exact release digest. |
| R6 | #49 → codex/developer-hub | A6. Run the browser check below. Verify graph links on staging, then serve website/ over HTTPS. |
| R7 | After R3, parallel with R4 | A7. Review scope-batch audio-only and workspace changes first. Extract reusable input handling to Stream Pack with fixtures, publish a revision, then refresh runtime pins, locks and affected manifests together. Require parity with existing graphs. |
| R8 | After R5 and gateway support | A8. [Desktop node](https://github.com/eliteprox/livepeer-ai-nodes/pull/4) and paid canary below. |

Use merge commits to retain ancestry. Retarget each child to main after its parent merges and before deleting the base. #49 already includes #43 via 1d068f1. Check the effective diff again after both parents land. #40 brings 53 commits across 75 files. Review build and dependency changes separately before marking ready.

## Remaining work

[Branch inventory](branch-review.csv) covers all 80 non-main origin heads before this site branch. Counts are per head and overlap. The patch column counts non-merge commits on the branch side of the symmetric difference with runner-deploy after excluding main ancestry and patch equivalents. Check merge resolutions separately. A zero is not a runtime test.

- 11 heads form the stack. Two are already ancestors of main. Both unique voice-agent-openapi commits have equivalents in #48.
- 16 dependency branches need fresh advisory and lockfile checks on the integrated tree. Retain existing reviews until supersession is verified.
- 50 other heads need port decisions. Review feat/scope-batch as the superset of scope. Compare feat/comfy_runner and feat/byoc-warmup-custom-nodes against the supervisor before importing any worker code. Group older container, TensorRT and OpenCV forks by shared ancestry. Use git range-diff and add a failing regression test before each selective port. Preserve original refs until their disposition is recorded.

## Desktop contract and network canary

Use a configurable HTTPS gateway origin. Keep bearer keys in the desktop credential store. Discover permitted IDs with GET /v1/models. Use the exact returned model ID for POST /v1/chat/completions or /v1/responses. Realtime uses the gateway WebSocket at /v1/realtime. See the [gateway contract](https://github.com/NE-Build-Track/inference-gateway/blob/375fa58d7cf09cc200fd2cafb7d902f47b9d1f44/docs/product-specs/models-and-responses.md).

Do not assume the models response includes openapi_url. Require a trusted app-to-model mapping from discovery or the pinned manifest in `website/schemas/manifest.json`. Each runner serves its own document on its own domain at a free control-plane GET; retrieve it without credentials, verify its digest against the manifest, enforce size limits and disable external references. Treat schemas as data. Never send keys to document servers or follow schema-provided servers. Intersect operations with explicit gateway support. Keep existing profiles and manual configuration when discovery is absent or incompatible.

Test missing metadata, a corrupt document, unauthorized models, cancellation, and no credential forwarding. Enable one supported model only after a real authorized request yields the expected output and matching accounting. Pause on routing, memory, session or billing discrepancies. Disable discovery and restore the previous profile, runner image, registration URLs and static build. Verify legacy streaming and a known request before resuming. Preserve old release assets for pinned clients.

## Verification and completion

Run from repository root with Chrome installed.

    uv run --no-project --with playwright --with pyyaml python scripts/check_developer_hub.py

Serve website/ alone. Run `python scripts/build_workflow_bundles.py` with PyYAML installed after changing pipeline inputs. Run `python scripts/write_schemas.py` after changing a document: it rewrites `website/schemas/` and `manifest.json` from the runner code, so the schema JSON stays byte-identical to what the runners serve. Refresh routes.js from document paths when updating the documents and rerun the browser check.

Snapshot evidence includes a clean git merge-tree of main with runner-deploy, six matching release SHA-256 digests and Chrome checks at 390 and 1440 pixels. Runtime, paid canary and deployment checks above remain pending. Close each task only after its acceptance evidence is linked from the review.

## Draft review updates

The CSV records the initial review tips before CI and host cleanup. Draft #51 subsequently added a combined runner based on #49. Review its dual-GPU registration and isolation independently of the website. Keep the catalog, live and combined deployments mutually exclusive on a shared registration.

For R7, scope-batch adds fa950a6 on top of scope. The eight changed files include a separate job handler and changes to the client, pipeline and server manager. Test audio-only input without a video producer, invalid workspace paths, simultaneous stream and batch requests, cancellation and cleanup. Compare against the current supervisor before extracting reusable logic. Keep the integrated ComfyUI pin instead of importing the older upgrade in cd34b3d.

The [Stream Pack fork](https://github.com/eliteprox/ComfyUI-Stream-Pack/pull/1) and [desktop foundation](https://github.com/eliteprox/livepeer-ai-nodes/pull/3) are separate reviews. Change runtime and snapshot pins together only after the fork lands. The [gateway proposal](https://github.com/NE-Build-Track/inference-gateway/issues/40) tracks discovery and media forwarding. The published release routes are retired: each runner now serves its own document on its own domain at a free control-plane GET, and the pinned manifest in `website/schemas/manifest.json` records each document's control path and digest.
