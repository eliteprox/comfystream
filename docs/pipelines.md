# Pipeline manifests, provisioning and hardware fit

A **pipeline manifest** declares everything a realtime workflow needs so a
runner can provision itself. It reuses the formats ComfyUI tooling already
reads, and adds only what they lack.

```
pipelines/<family>/<name>/
  pipeline.yaml      manifest (id, workflow, snapshot, models, x-comfystream)
  snapshot.yaml      ComfyUI-Manager snapshot: pinned node packs (save-snapshot format)
```

| Part | Format | Installed by |
| --- | --- | --- |
| Node packs | ComfyUI-Manager snapshot (`git_custom_nodes: {url: {hash}}`) | `comfy node restore-snapshot`, or `cm-cli.py restore-snapshot` when comfy-cli is absent |
| Single-file models | comfy-lock.yaml `models` entries (`url`, `paths`, `hashes` SHA256) | download + SHA256 check |
| Diffusers repos | `hf: {repo, revision, allow}` (extension) | `huggingface_hub.snapshot_download` at the pinned revision |
| TensorRT engines | `x-comfystream.engines` (`output`, `run`) | the pack's own build script, re-run per GPU compute capability |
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
- If `COMFYSTREAM_ENV_ROOT` is set and `<root>/<env_group>/bin/python` exists, the pipeline's worker process runs under that interpreter. This is how pipelines with conflicting dependencies share one runner.

## Provision

```bash
# inside the runner container (the image has the module on PYTHONPATH)
python -m comfystream.pipelines.provision configs/realtime.yaml --dry-run
python -m comfystream.pipelines.provision configs/realtime.yaml
python -m comfystream.pipelines.provision pipelines/streamdiffusion/sd-turbo-controlnet --only engines
```

- Every step checks first and is skipped when already satisfied, so the command can be re-run.
- Results go to `<workspace>/.comfystream/provisioned.json`.
- Models need network access. Runtime keeps `HF_HUB_OFFLINE=1`.
- Engines need the target GPU, because they are built for its compute capability.
- When installed as a package, the commands are `comfystream-provision` and `comfystream-fit`.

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
- The UNet, VAE and ControlNet engines for StreamDiffusion are built by StreamDiffusion on the first load for each GPU arch. They are dynamic-shape: 384–1024 px, batch 1–4. Only pack-specific engines, such as Depth-Anything, are listed under `engines`.
