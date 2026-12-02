# ComfyUI-Stream-Pack: node packs and pipelines inventory

Survey of `livepeer/ComfyUI-Stream-Pack`, its branches and its forks, taken
2026-12-01 with `gh api compare` against `main`. It sorts the code into node
packs by dependency stack, lists which working pipelines each can back, and
gives the manifest status of each pipeline (`docs/pipelines.md`,
`pipelines/index.yaml`).

## 1. What exists

| Source | Last change | Nodes / content | Dependency stack |
| --- | --- | --- | --- |
| `main` | 2025-09-25 | `FeatureBankAttentionProcessor` (StreamV2V temporal consistency); `FaceMeshNode`, `FaceMeshDrawNode`, `FaceMeshMaskNode` (MediaPipe); `SuperResolutionModelLoader`, `SuperResolutionUpscale` (OpenCV DNN); `AudioTranscriptionNode`, `SRTGeneratorNode` (faster-whisper) | one global requirements.txt: mediapipe, opencv-contrib, faster-whisper, diffusers |
| `codex/capability-platform` (PR #47, draft) | 2026-11-02 | `stream_pack/` package: capability descriptors (whisper, wan-video, flux-image, qwen-chat/edit/speech, birefnet, triposr, ace-music), catalog, IPC, `legacy` (FluxKleinStream, Load/SaveTensor and others, moved from comfystream), `video_tools` | extras `legacy`/`media`/`language`/`chat`, two lock files (chat needs transformers ≥5.2, media 4.57) |
| `add_batched_denoising` | 2025-03-28 | batched-denoising node + 4 SD1.5 TensorRT example workflows (feature bank, multi-ControlNet, depth, face mesh) | torch, comfy samplers |
| `add-stream-sampler-nodes`, `fix/rcfg-integration`, `fix/rcfg-implementation` | 2025-03 → 2025-05-07 | `StreamBatchSampler`, `StreamScheduler`, `StreamFrameBuffer`, `control_base`: StreamDiffusion-style batched denoising with RCFG, written as native ComfyUI sampler nodes (no StreamDiffusion library) | torch only |
| `pyproject`, `revert-42-fix/sample-rate-default-max` | 2025-09 | registry metadata (already on main); one whisper sample-rate revert | — |
| fork `ryanontheinside` `feat/image_segmentation` | 2025-04-10 | MediaPipe image segmentation node | mediapipe; **pins protobuf==4.25.6** |
| fork `JJassonn69` `super-resolution` | 2025-04-22 | FSRCNN 2x upscale example workflow (nodes already on main) | — |
| forks `eliteprox`, `muxionlabs`, `pschroedl` | — | no commits beyond `livepeer/main` | — |

Related packs that the repo's workflows use and that live elsewhere:
`muxionlabs/ComfyUI-StreamDiffusion` (StreamDiffusion TensorRT),
`ryanontheinside/ComfyUI_TensorRT` (static/dynamic SD1.5 engines),
`yuvraj108c/ComfyUI-Depth-Anything-Tensorrt`, `yondonfu/ComfyUI-Torch-Compile`.

## 2. Dependency conflicts that decide the split

- **protobuf.** StreamDiffusion `@233f866` and the livepeer gateway need protobuf ≥6.31.1; the segmentation fork pins 4.25.6. MediaPipe segmentation can't share an interpreter with StreamDiffusion.
- **transformers.** PR #47 already found that chat (≥5.2) and media (4.57) can't resolve together.
- **diffusers.** FLUX.2 Klein needs upstream ≥0.39; ComfyUI-StreamDiffusion's requirements name a diffusers fork. The live image currently runs both on upstream 0.39.
- **Load path.** ComfyUI imports every custom node into one process, so these conflicts mean separate interpreters (`env_group`, which spawns each realtime pipeline under `$COMFYSTREAM_ENV_ROOT/<group>/bin/python`), not separate folders.

## 3. Proposed packs (hub and spoke)

| Pack | Contents | env_group | Home |
| --- | --- | --- | --- |
| **stream-pack core** (hub) | Load/Save tensor I/O, manifest schema, pipeline index, capability catalog | any (light) | `livepeer/ComfyUI-Stream-Pack` (PR #47 `stream_pack`) |
| **stream-pack media** | FaceMesh, FeatureBank, SuperResolution, video tools | `media` | Stream-Pack extra `media` |
| **stream-pack speech** | AudioTranscription, SRT | `speech` | Stream-Pack extra `language` |
| **stream-sampler** | StreamBatchSampler / StreamScheduler / StreamFrameBuffer + RCFG, revived from the `fix/rcfg-*` branches | `sd-native` | new spoke, or a Stream-Pack extra once rebased on main |
| **streamdiffusion-trt** | ComfyUI-StreamDiffusion fork | `streamdiffusion` | `muxionlabs/ComfyUI-StreamDiffusion` (spoke) |
| **flux** | FluxKleinStream | `flux` | Stream-Pack `legacy` today; spoke candidate |
| **segmentation** | MediaPipe ImageSegmentation (protobuf 4.x) | `mediapipe-legacy` | the fork, until mediapipe supports protobuf ≥6 |

## 4. Pipelines

| Pipeline | Packs | Status | Manifest |
| --- | --- | --- | --- |
| `live/flux-klein` | flux | production (eliteprd1) | `pipelines/flux/flux-klein` |
| `live/sd-turbo` | streamdiffusion-trt | production | `pipelines/streamdiffusion/sd-turbo` |
| `live/sd-turbo-controlnet` | streamdiffusion-trt + Depth-Anything TRT | staged, deploy in ELI-325 | `pipelines/streamdiffusion/sd-turbo-controlnet` |
| `live/sdxl-turbo` | streamdiffusion-trt | needs a GPU run | `pipelines/streamdiffusion/sdxl-turbo` (example config) |
| SD1.5 depth + face TRT | ComfyUI_TensorRT, Depth-Anything TRT, Torch-Compile, stream-pack media (FaceMesh, FeatureBank) | workflows exist (`workflows/comfystream/sd15-*`); never deployed as a realtime pipeline; needs a GPU run | `pipelines/sd15/depth-face-trt`. Drafted with `comfystream.pipelines.init`, then completed: every model pinned by revision and sha256, the Depth-Anything and static DreamShaper engine recipes, and prompts routed to `CLIPTextEncode.text` via `param_inputs`. Its four node packs are on other commits than the live image ships, so it needs its own runner image until each env group has its own `custom_nodes`. |
| SD1.5 native stream sampler | stream-sampler | stale branches; needs rebase and testing | none yet |
| FSRCNN 2x upscale | stream-pack media | example workflow in the JJassonn69 fork | none yet. The node downloads its models from raw GitHub URLs into its own folder; they need pinning as `url` models with sha256 |
| Live subtitles (whisper → SRT) | stream-pack speech | workflow `audio-transcription-api.json` | none yet. Needs an audio-in realtime backend (comfy_workflow is video→video) |
| Background segmentation | segmentation | fork only | none yet (protobuf conflict, §2) |
| Catalog capabilities (whisper, flux-image, birefnet, …) | stream-pack core + extras | served by the catalog runner | `kind: capability` is in the schema; descriptors not migrated yet |

## 5. Next steps, in order of value

1. GPU-test `sd15.depth-face-trt` on its own runner image. Its manifest is complete; the DreamShaper DMD repo moved from `aaronb/` to `ZeqiangLai/`, and `configs/models.yaml` still uses the old name, which redirects.
2. Rebase the stream-sampler branches onto main as their own pack. This gives a StreamDiffusion-style pipeline with standard ComfyUI loaders and no TensorRT build.
3. Move the PR #47 capability descriptors onto `kind: capability` manifests, so the catalog runner and the live runner share one format.
4. Publish `contracts/pipeline-manifest.schema.json` and `pipelines/index.yaml` from Stream-Pack, the hub.
