# Handoff: deploy `live/sd-turbo-controlnet` (ComfyStream live runner)

Status (2026-12-01): **code complete, unit-tested, verified against the current
production image without a GPU. Not yet run on a GPU, not yet deployed.** This
handoff is for the deploying agent. No secrets are in this file; §9 says where
they live.

---

## 1. What ships

A new realtime pipeline, `live/sd-turbo-controlnet`, for a karaoke client in
Rotterdam. It is staged **beside** the client's current `live/sd-turbo`, which
stays unchanged until the client signs off.

- SD-Turbo img2img through StreamDiffusion TensorRT. Three SD2.1 ControlNets load at boot: depth (`depth_tensorrt`), soft edge (HED / `soft_edge`) and color (`passthrough`). They hold the performer's shape through the restyle.
- Defaults are the client's known-good Daydream values: 25 steps, `t_index_list [0,10,20,24]`, delta 0.6, guidance 1.0, depth 0.5, soft edge 0.2, color 0.15.
- Live params (`POST /update` mid-session; also accepted on `/stream`):

| param | range | effect |
| --- | --- | --- |
| `depth_scale` | 0–1 | depth ControlNet strength (holds the performer) |
| `soft_edge_scale` | 0–1 | soft-edge strength (sharpens faces) |
| `color_scale` | 0–1 | color strength (keeps the room's lighting) |
| `t_index_list` | 1–4 ascending ints, each ≤ 24 | denoise strength; lower first index means a stronger restyle |
| `guidance_scale` | 0.1–20 | prompt adherence |
| `delta` | 0–3 | residual noise and variation |
| `prompt_transition_s` | 0–10 | slerp ease between prompts or presets; 0 cuts |
| `prompt`, `negative_prompt` | text | as before |

- Presets: `neon-stage`, `watercolor`, `anime`, and `classic` (the old light restyle with ControlNets at 0).
- New built-in fallback, on every pipeline: `fallback: "last"` holds the last generated frame while the session is paused or stalled. `"#000000"` gives black. The default is still the slate.

## 2. Source code

| Repo | Branch | Commit | Contents |
| --- | --- | --- | --- |
| `eliteprox/comfystream` (GitHub) | `feat/pipeline-manifests` | head of the branch (`c66c3bb` or later) | pipeline, params, fallback, manifests, provisioner, fit tool, build change |
| `muxionlabs/ComfyUI-StreamDiffusion` (GitHub) | `feat/multi-controlnet-live-params` | `13e44c2` | multi-ControlNet config, per-ControlNet live scales, prompt easing |

The comfystream branch is based on `feat/voice-agent-runner`, not `main`. It
also contains `e806e3d`, the voice runner, which is already deployed separately.

Key comfystream paths:

| Path | What |
| --- | --- |
| `configs/realtime.yaml` | `sd-turbo-controlnet` entry: app, port 8722, GPU, cold policy, price. It references the manifest. |
| `pipelines/streamdiffusion/sd-turbo-controlnet/pipeline.yaml` | manifest: workflow, models (pinned HF revisions, Depth-Anything ONNX with sha256), engine build, params, presets |
| `pipelines/streamdiffusion/sd-turbo-controlnet/snapshot.yaml` | ComfyUI-Manager snapshot: node pack commits |
| `workflows/comfystream/sd-turbo-controlnet-streamdiffusion-trt-api.json` | the ComfyUI workflow |
| `src/comfystream/pipelines/` | `manifest.py`, `provision.py` (`python -m comfystream.pipelines.provision`), `fit.py` |
| `src/comfystream/realtime/` | params, ControlNet param mapping (`comfy_backend.py`), `last` fallback, manifest resolution (`spec.py`) |
| `docker/Dockerfile.capability-runtime` | live builds now move node packs to their manifest pins |
| `docs/pipelines.md` | manifest, provision and fit reference |
| `test/test_realtime.py`, `test/test_pipelines.py` | 76 tests |

## 3. Target host (current production)

- **Host:** `eliteprd1`. Container `live-runner-comfystream`, image `comfystream-live:d90eae9` (`c54b09f4f388`), host networking.
- **GPU:** RTX 3090 Ti `GPU-745244ef-3615-57bd-458f-299fe2289f5a` (sm86). Capacity group `eliteprd1-3090ti`. Only one realtime pipeline is loaded at a time; flux-klein is warm and the others swap in cold.
- **Volumes:** `/livepeer/ai/data/models` → `/workspace/ComfyUI/models` (HF cache and engines); `/livepeer/ai/data` → `/app/storage`.
- **Model cache:** already holds sd-turbo, taesd and the three `thibaud/controlnet-sd21-*` repos at the pinned revisions.
- **Missing:** the Depth-Anything ONNX and its TensorRT engine (`models/tensorrt/depth-anything/` is empty). Provisioning creates both (§5).
- **Config path:** the container currently reads `COMFYSTREAM_REALTIME_CONFIG=/workspace/comfystream/configs/realtime.yaml`, the base image's copy. The new image carries the new config at `/opt/migration-source/configs/realtime.yaml`. The deploy **must** point the variable there (§6). Apart from the added entry, that file is byte-identical to what production runs today.

## 4. Build the image

Build from a **clean clone**. `scripts/build_capability_runtime.py` refuses a
dirty tree and archives only committed source.

```bash
git clone --branch feat/pipeline-manifests https://github.com/eliteprox/comfystream /tmp/cs-build
cd /tmp/cs-build
python scripts/build_capability_runtime.py \
  --base-image comfystream-build-base:95eb78a4bb1635bfc42120d6bc90b1726d26f333a38a1b4ecbea3e31196797ec \
  --role live \
  --venv /workspace/miniconda3/envs/comfystream \
  --uv-bin /workspace/miniconda3/envs/comfystream/bin/uv \
  --tag comfystream-live:$(git rev-parse --short HEAD) \
  --record /tmp/comfystream-live-build.json
```

- The base, venv and uv values are the ones `comfystream-live:d90eae9` was built with (`docker history`).
- The build needs network access. For live images it runs `python -m comfystream.pipelines.provision … --only nodes`. That moves ComfyUI-StreamDiffusion from `d2206e5` to `13e44c2` with a git checkout only (no pip, because the dependency files are identical). This was verified against the current image.
- Expected build log line: `ComfyUI-StreamDiffusion: d2206e5 -> 13e44c2 (dependencies unchanged; checkout only)`.

## 5. Provision models and engines on the host (one-off, needs the GPU)

Run this while no stream is active. The Depth-Anything engine build uses the
3090 Ti for a few minutes.

```bash
IMAGE=comfystream-live:<short-sha>
docker run --rm --gpus device=GPU-745244ef-3615-57bd-458f-299fe2289f5a \
  -v /livepeer/ai/data/models:/workspace/ComfyUI/models \
  -e HF_HUB_CACHE=/workspace/ComfyUI/models \
  --entrypoint python "$IMAGE" \
  -m comfystream.pipelines.provision /opt/migration-source/configs/realtime.yaml --dry-run
# then the same command without --dry-run
```

- Expected plan:
  - `nodes` and all five HF models show `ok`.
  - `model depth-anything-v2-vitb-onnx` is planned (391 MB download, sha256-checked).
  - `engine depth-anything` is planned.
- A second run must show every step `ok`.
- The engine lands at `/livepeer/ai/data/models/tensorrt/depth-anything/depth_anything_vitl14-fp16.engine`.
- Hardware check: `python -m comfystream.pipelines.fit /opt/migration-source/configs/realtime.yaml` in the same container.

## 6. Replace the running container

Use the existing tool `scripts/replace_capability_runner.py`. It stops the old
container, starts the new one with the same host config, waits for health, and
rolls back automatically on failure.

1. Snapshot the current container on the host:
   ```bash
   docker inspect live-runner-comfystream > snapshot.json
   chmod 600 snapshot.json
   ```
   It contains the orchestrator secret. Keep it host-local and never paste it anywhere.
2. Write `plan.json` (mode 0600) next to it:
   - `name`: `live-runner-comfystream`
   - `snapshot`: path to `snapshot.json`
   - `image`: the new tag
   - `environment`:
     - `COMFYSTREAM_REALTIME_CONFIG`: `/opt/migration-source/configs/realtime.yaml`
     - `COMFYSTREAM_RUNTIME_IMAGE`: the new image reference
   - `command`: copy `Config.Cmd` from `snapshot.json` unchanged
   - `health_url`: `http://127.0.0.1:8991/healthz`
3. Run `python scripts/replace_capability_runner.py --plan plan.json`.
4. Rollback: the tool restores the old container on any startup or health failure. To roll back by hand later, run the same tool with `image: comfystream-live:d90eae9` and the old config path.

## 7. Warm up and verify

1. `curl -s http://127.0.0.1:8722/status`. Expect:
   - `params` lists `depth_scale`, `soft_edge_scale`, `color_scale`, `t_index_list`, `guidance_scale`, `delta` and `prompt_transition_s`;
   - `presets` includes `classic`;
   - `fallbacks` includes `last`.
2. `curl -s http://127.0.0.1:8721/status` (sd-turbo) and `:8720` (flux-klein) still answer as before.
3. **Warm it before the client connects.** The first load builds the UNet, VAE and ControlNet TensorRT engines for sm86, which takes several minutes, longer than the advertised 45 s cold start. Start one session through the normal gateway path, or `POST :8722/stream`. Watch the container logs until frames flow, then end the session. The engines persist in the models volume (`ComfyStream--engines/sm86`).
4. On the client's rig, or with any camera:
   - **Depth sweep:** `/update {"depth_scale": 0}` then `{"depth_scale": 1}`. The performer should hold at higher values, and there must be **no reload**: no new `Running warmup` lines in the log after the first.
   - **Step count:** `/update {"t_index_list": [16, 24]}` then `{"t_index_list": [0, 10, 20, 24]}`. Changing the length must work live.
   - **Easing:** switch presets with `prompt_transition_s: 2`. The look should ease rather than cut.
   - **Pause:** `/pause` with session `fallback: "last"` holds the frame; `"#000000"` gives black.
5. Record VRAM, the actual cold start and fps at 4 steps on the 3090 Ti. Put them in the manifest (`requirements.min_vram_mb`, `realtime.cold_start_s`).
6. Regression check on `live/sd-turbo`: one prompt change mid-session. The node now sends prompts as a one-entry blend list.

## 8. Deploying on another platform

The pipeline doesn't depend on eliteprd1. A host or platform needs:

- **GPU:** sm86 or newer with ~10 GB free (estimate until measured). `comfystream-fit --gpus-json` checks planned hardware without the GPU present.
- **Image:** the image from §4, or any comfystream live image plus `python -m comfystream.pipelines.provision <config> --only nodes`.
- **Model volume:** a persistent volume mounted at `/workspace/ComfyUI/models`, provisioned once with §5. That step needs the target GPU for the engine and network access for models. Runtime runs offline (`HF_HUB_OFFLINE=1`).
- **Runtime configuration:**
  - `COMFYSTREAM_REALTIME_CONFIG` pointing at a realtime.yaml whose entry references the manifest;
  - the orchestrator URL and secret, and the runner URL, as in the current `Config.Cmd`;
  - the worker ports (8720–8722) reachable from the runner process.
- **Engines are per GPU arch:** sm86 for the 3090 Ti, sm89 for the 4090, sm120 for the 5090. Each new arch builds its own on first load (and the provisioner rebuilds Depth-Anything). Pre-warm before traffic.
- **5090:** first use of TRT 10.12, cu128 torch and the xformers pin on sm120 has not been verified.

## 9. Secrets

- The orchestrator secret lives in the running container's `Config.Cmd` (`--orchSecret`) and therefore in any `docker inspect` snapshot. Keep snapshots and plans host-local, mode 0600.
- `FAL_KEY` / `FAL_KEY_FILE` are in the container environment.
- None of these are needed to build or provision.

## 10. Open items

- GPU verification (§7) has not been done; this is the first run with three ControlNets and 4 steps.
- VRAM and cold start in the manifest are estimates.
- Once the client signs off, point `sd-turbo` at the new workflow (or retire it) in a follow-up change.
- The client reported that `livepeer/streamdiffusion` drops `controlnets` and `delta` on `/api/blending`. That is a different service; forward it to its owners.
