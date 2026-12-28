# Pipeline manifests, provisioning and hardware fit

A **pipeline manifest** declares everything a realtime workflow needs so a
runner can provision itself. It reuses the formats ComfyUI tooling already
reads, and adds only what they lack.

```
pipelines/<family>/<name>/
  pipeline.yaml      manifest (id, workflow, snapshot, models, x-comfystream)
  snapshot.yaml      ComfyUI-Manager snapshot: pinned node packs (save-snapshot format)
```

Current manifests:

| Manifest | Pipeline | Notes |
| --- | --- | --- |
| `flux/flux-klein` | `live/flux-klein` | FLUX.2 Klein 4B; node from the stream-pack package; own HF cache |
| `streamdiffusion/sd-turbo` | `live/sd-turbo` | prompt-only restyle |
| `streamdiffusion/sd-turbo-controlnet` | `live/sd-turbo-controlnet` | depth / soft-edge / color ControlNets, live scales |
| `streamdiffusion/sdxl-turbo` | (example config) | SDXL-Turbo; not yet run on a GPU |
| `sd15/depth-face-trt` | (not deployed) | SD1.5 DMD TensorRT + depth/face ControlNets + feature bank; not yet run on a GPU |

| Part | Format | Installed by |
| --- | --- | --- |
| Node packs | ComfyUI-Manager snapshot (`git_custom_nodes: {url: {hash}}`) | `comfy node restore-snapshot`, or `cm-cli.py restore-snapshot` when comfy-cli is absent |
| Single-file models | comfy-lock.yaml `models` entries (`url`, `paths`, `hashes` SHA256) | download + SHA256 check |
| Diffusers repos | `hf: {repo, revision, allow}` (extension) | `huggingface_hub.snapshot_download` at the pinned revision |
| TensorRT engines | `x-comfystream.engines` (`output`, `run`; placeholders `{sm}`, `{workflow}`, `{workflow_sha}`, `{id}`, `{workspace}`, `{output}`) | the pack's own build script, or `python -m comfystream.pipelines.engines streamdiffusion`, per GPU arch |
| Hardware | `x-comfystream.requirements` (`min_vram_mb`, `min_compute_capability`) | `comfystream-fit` |
| Realtime defaults | `x-comfystream.realtime` (backend, model, options, presets, env) | `configs/realtime.yaml` via `pipeline:` |

The format reference is the docstring in `src/comfystream/pipelines/manifest.py`.
Quote hashes and revisions in YAML, because an all-digit value would otherwise
load as a number. The loader rejects unquoted hashes and revisions.

## Pipeline vs. deployment

A manifest says what a pipeline is. A `realtime.yaml` entry says where and how it
runs:

```yaml
pipelines:
  sd-turbo-controlnet:
    pipeline: ../pipelines/streamdiffusion/sd-turbo-controlnet   # relative to this file
    app: live/sd-turbo-controlnet
    port: 8722
    gpu: GPU-...
    policy: cold
    price: 0.35
```

How the entry and the manifest combine:
- Values in the entry override the manifest's.
- `options`, `env` and `presets` merge key by key.
- The resolved spec carries `options.pipeline_id` and `options.pipeline_revision`. The revision is a sha256 over the workflow bytes, node commits, model pins, engine recipes and realtime options. It excludes ports, prices and GPUs.
- `options.param_schema` defines params for this pipeline only (`{name: {type: str|int|float|list, description, minimum, maximum, choices, max_items}}`). List them in `options.params` too. A param reaches the prompt node's input of the same name; list values arrive as comma-separated strings.
- `options.param_inputs` routes a param to a differently named input or another node (`{prompt: "5.text", negative_prompt: "6.text"}` for CLIPTextEncode graphs).
- `options.stream_id_nodes` lists nodes whose `stream_id` input receives the session id (empty between sessions), so a node can tell when a new stream starts. ComfyUI-StreamDiffusion's sampler then cuts to the session's prompt and refills its denoising batch from the session's first frame.
- `options.size_nodes` lists nodes whose `width`/`height` follow the pipeline's. With StreamDiffusion's dynamic engines (384–1024 px), the same manifest can serve several resolutions without new engines. See `configs/realtime.4090-5090.example.yaml` (`sdxl-turbo-768`).
- If `COMFYSTREAM_ENV_ROOT` is set and `<root>/<env_group>/bin/python` exists, the pipeline's worker process runs under that interpreter. This is how pipelines with conflicting dependencies share one runner.

## Provision

```bash
# inside the runner container (the image has the module on PYTHONPATH)
python -m comfystream.pipelines.provision configs/realtime.yaml --dry-run
python -m comfystream.pipelines.provision configs/realtime.yaml
python -m comfystream.pipelines.provision pipelines/streamdiffusion/sd-turbo-controlnet --only engines
```

- Every step checks first and is skipped when already satisfied, so the command can be re-run.
- Results go to `<workspace>/models/.comfystream/provisioned.json`, on the model volume.
- With `COMFYSTREAM_REQUIRE_PROVISIONED=1`, the live runner refuses to register a
  manifest pipeline whose current revision is not recorded there as complete.
- Models need network access. Runtime keeps `HF_HUB_OFFLINE=1`.
- Hugging Face snapshots go to the cache the pipeline reads at runtime: its `realtime.env.HF_HUB_CACHE`, or `--hf-cache`. If that directory doesn't exist (its volume isn't mounted), the step fails instead of downloading into the container.
- Engines need the target GPU, because they are built for its compute capability.
- When installed as a package, the commands are `comfystream-provision` and `comfystream-fit`.

## Author a manifest

```bash
python -m comfystream.pipelines.init workflow.json --api workflow-api.json \
    --id family.name --out pipelines/family/name [--registry]
```

This drafts `pipeline.yaml`, `snapshot.yaml` and `workflow-api.json` from a
UI-format workflow:
- Node packs come from each node's `properties`. `aux_id` + commit becomes a git node; `cnr_id` + version becomes a registry node; `cnr_id` + commit becomes a git node when `--registry` can resolve its repo.
- Models come from `properties.models`.
- Every other model-looking widget value, and anything the workflow doesn't say (hashes, revisions, engines, requirements), is left as a `TODO`. The loader rejects manifests that still contain TODOs.

## Fit

```bash
python -m comfystream.pipelines.fit configs/realtime.yaml               # this machine's GPUs
python -m comfystream.pipelines.fit configs/realtime.yaml --gpus-json gpus.json   # plan for other hardware
```

For each GPU, `comfystream-fit` lists the pipelines that fit and the ones that
don't, with the reason. It also suggests a `capacity.gpus` value for
realtime.yaml, based on how many pipelines can stay loaded together. Packing
uses each manifest's `min_vram_mb`, so replace the estimates with measured
numbers, for example from `scripts/monitor_pid_resources.py`.

## Current limits

- Node packs share one `custom_nodes/` directory. Two env groups that need different commits of the same pack can't share a runner yet.
- A snapshot restore installs each pack's requirements into the interpreter that runs it. On the live-runner image, the provisioner skips the restore when every pack is already at its pinned commit.
- StreamDiffusion manifests pre-build the UNet, ControlNet and VAE engines (dynamic-shape: 384–1024 px, batch 1–4) with `compile_engines_only`, into the `engine_root/sm<cc>` the runtime loads from. A marker per workflow version records the build. Engines from before markers existed are rebuilt once; StreamDiffusion skips engines that already exist.
- Resolution is a deployment setting (`options.width`/`height` with `size_nodes`), not something a session can change mid-stream.
- `fit` packs largest-first across every manifest it is given. It doesn't follow the GPU assignment in realtime.yaml.
