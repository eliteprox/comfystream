# Worker validation infrastructure plan

Status: **plan + owner decisions applied (second round, 2026-12-30).** Nothing is
provisioned; no new workflow was pushed, no runner registered, nothing installed on
remote hosts. Written 2026-12-30 after a read-only discovery pass over the repo, the
local SSH/platform tooling, prior agent transcripts, and
`hickory-platform/infra/hickory/OPERATIONS.md`; updated the same day with the
owner's decisions (Q2/Q5/Q7/Q9 resolved — see §5) and a second live connectivity
round (WireGuard tunnel up; eliteprd3 SSH still closed).

Facts and assumptions are tagged **[fact]** (verified this round, source noted) or
**[assumption]** (needs owner confirmation).

---

## 1. Findings

### 1.1 The machines

| Host | What it is | Evidence |
| --- | --- | --- |
| `eliteprd1` | x86 GPU worker host. Runs comfystream runners in capacity groups `eliteprd1-ada4000` (RTX 4000 Ada: FLUX, BiRefNet, Whisper, ACE-Step, TripoSR) and `eliteprd1-3090ti` (session apps). The CUDA 12.8 media image resolved cleanly here. | [fact] prior transcripts (builder-core project); `docs/capability-platform.md` line 41 |
| `eliteprd2` | Hickory LAN host. Runs a dedicated OpenBao K3s agent (`hickory-bao-2`, LXD container, local volume `bao-eliteprd2-data`). Target for TTS-app deployment in a prior session; deployment never happened from the dev box. | [fact] `hickory-platform/infra/hickory/OPERATIONS.md` |
| `eliteprd3` | x86 GPU worker host, WAN name `ai3.eliteencoder.net` (`38.64.28.233:8936`). Runs `eliteprd3-4090a-flux-image` — **an RTX 4090** running the same FLUX model as eliteprd1. It is an enrolled Portainer environment (id 8). Prior session wanted to deploy Qwen3-TTS here. | [fact] chatlpt `docs/references/orchestrators.md:62`, Portainer enrollment list in prior transcripts |
| `eliteprd4` | x86 host with the go-livepeer orchestrators (blueclaw, token-priced fork + stock V1), Portainer, and the isolated ARM64 BuildKit builder VM (3.5 GiB RAM, 70 GiB disk, QEMU TCG, egress-restricted). | [fact] OPERATIONS.md, pymthouse HANDOVER |
| `eliteprd5/6/7` | Physical **ARM64 Rock 5B** machines, each running a K3s VM (`hickory-k3s-{5,6,7}` at 192.168.1.86/87/88; Ubuntu 24.04 ARM64, 4× Cortex-A76 vCPUs, 8 GiB RAM, 112 GiB sparse NVMe each). They form the 3-node etcd cluster for the Hickory platform (platformctl deploys onto it). eliteprd6 also hosts the 512 GiB SeaweedFS S3 backup replica VM; eliteprd7 hosts the primary SeaweedFS S3 gateway. | [fact] OPERATIONS.md §"K3s cluster" |

**Important consequence:** "eliteprd5-7" is not one box — it is three ARM64 Rock 5B
machines (or the K3s cluster they carry). A "very fast" PyPI mirror on 4× A76 cores
per host is CPU-limited on TLS/zip serving; this shapes Design B (§4).

### 1.2 Access from this dev box

- **[fact]** This box is on `10.10.8.61` (`enp12s0`). The DC hosts are on the Hickory
  LAN `192.168.1.x`, behind WAN `38.64.28.233`.
- **[fact, updated 2026-12-30]** The `hickory-dc` WireGuard tunnel **is up on this
  box** (`/etc/wireguard/hickory-dc.conf`; interface address `192.168.5.7/32`, peer
  endpoint `38.64.28.233:51820`, allowed IPs `192.168.1.0/24` + `192.168.5.1/32`,
  handshake current, traffic flowing). DC DNS at `192.168.5.1` resolves
  `eliteprd1`→192.168.1.176, `eliteprd2`→192.168.1.222, `eliteprd3`→**192.168.1.177**.
- **[fact, updated 2026-12-30]** Connectivity through the tunnel: eliteprd1 (.176:22),
  eliteprd2 (.222:22) and the eliteprd5/6/7 K3s VMs (.86/.87/.88:22) all **answer**;
  **eliteprd3 (.177) does not** — :22 times out, :7216 refused, :8936 (orchestrator)
  open. So eliteprd3's SSH is firewalled or disabled; that is the one remaining
  owner action (Q2). No local key (`id_ed25519`, `id_rsa.key`,
  `rock5b-cluster.key`, `eliteencoder-nc.key`) is yet accepted by any DC host
  (publickey denied where :22 answers).
- **[fact]** No `~/.ssh/config` entries exist for any `eliteprd*` host. `~/.ssh/` has an
  `eliteencoder-nc.key` that nothing references. WAN port 22 is filtered and the
  previously-used jump `elite@38.64.28.233:7216` times out (both re-verified).
- **[fact]** Admin access to eliteprd5/6/7 is documented as: EliteDev machine →
  `hickory-dc` WireGuard interface → OpenSSH ProxyJump with the local Rock 5B operator
  identity (OPERATIONS.md). The tunnel half now exists on this box; the identity
  half is the pending key authorization above.
- **[fact]** Deployment-shaped access to eliteprd3 exists only through the **Portainer
  API** (environment id 8), held by Systems Engineers 1/2, not by this box's agents.
- **[fact]** `platformctl` is installed and authenticated here (user `akadmin`,
  `platform:hickory:admin`). It manages the Hickory K3s platform: projects, preview/
  production releases, secrets, databases, domains. It is a PaaS CLI, **not** a raw
  host-provisioning tool; it does not register GitHub runners or install system
  services. 12 projects are registered, including `eliteprox/comfypeer` and the
  `code/hickory-platform` repo itself.
- **Conclusion (updated 2026-12-30): the tunnel exists; SSH authorization on
  eliteprd3 is the remaining owner action.** With it, all provisioning steps below
  become executable from this box (runner registration, host audit).

### 1.3 The comfystream worker build pipeline today

All paths relative to the repo root; branch `codex/capability-platform` untouched.

- **Base image** — `docker/Dockerfile.base` **[fact]**:
  - `FROM nvidia/cuda:12.8.1-devel-ubuntu22.04` (build-arg `BASE_IMAGE`), miniconda,
    Python 3.12, conda env `comfystream` with `ffmpeg=7`, cuDNN 9.8 via conda,
    **TensorRT 10.12.0.36** SDK downloaded from NVIDIA and its cp312 wheel installed,
    `nvidia-modelopt[hf]`, `numpy<2.0.0`.
  - Clones **ComfyUI v0.3.76** and ComfyUI-Manager; installs
    `src/comfystream/scripts/constraints.txt` plus ComfyUI requirements under that
    constraint; `pip install -e .[server]`; runs `setup_nodes.py --config
    ${NODES_CONFIG}` (nodes.yaml variants select custom-node sets) and
    `entrypoint.sh --opencv-cuda`.
  - Entrypoint runs `server/byoc.py` (BYOC ComfyStream server, pytrickle, port 8000).
- **Worker image** — `docker/Dockerfile` **[fact]**: `FROM ${BASE_IMAGE}` (defaults to
  `livepeer/comfyui-base:latest`), adds supervisor, nvm/Node 18, builds the `ui/`
  frontend (`npm install && npm run build`), exposes 8188/8889/3000.
- **Variant Dockerfiles** **[fact]**: `Dockerfile.live-runner` (light base built from
  `configs/nodes-live-runner.yaml`, `docker/requirements.live-runner.txt` pins
  diffusers 0.39.0 / **transformers 4.57.3**), `Dockerfile.ffmpeg-runner`,
  `Dockerfile.capability-runtime` (explicitly "never local models"), `Dockerfile.opencv`,
  `Dockerfile.swarm-contract`.
- **Models are NOT in the image** **[fact]**. Two distribution mechanisms exist:
  1. **Host bind mounts** — `docker-compose.live-runner.yml` mounts
     `${COMFYSTREAM_MODELS_DIR:-/livepeer/ai/data/models}` → `/workspace/ComfyUI/models`
     and a FLUX.2-klein HF cache (~15 GB). GPU pinned by NVIDIA device UUID.
  2. **Host-side setup script** — `src/comfystream/scripts/setup_models.py` downloads
     from HuggingFace into a workspace.
  No committed Dockerfile builds a "models layer" image. **RESOLVED (owner,
  2026-12-30): host bind-mount volumes are the correct mechanism** — the validation
  runner mounts `/livepeer/ai/data/models` (read-only) exactly as
  `docker-compose.live-runner.yml` does; no model-layer image and no smoke-time
  model download. Q5 closed.
- **CI today** **[fact]** (`.github/workflows/`, fork `eliteprox/comfystream`):
  - `docker.yaml` / `docker-streamdiffusion.yaml`: build base on
    `[self-hosted, linux, gpu]`, worker on `[self-hosted, linux, amd64]`, push to
    **Docker Hub** (`livepeer/*`-style tags, `CI_DOCKERHUB_*` secrets), registry-backed
    buildx cache (`:build-cache` tags), 200-minute timeout. On the old branches these
    were triggered by **every PR and every push to main** — including PRs from forks,
    i.e. untrusted code on self-hosted DC runners. **RESOLVED (verified 2026-12-30):
    fork `main` already carries the fix** — commit `7fdb6a93` (2026-12-28) reduced both
    workflows to `workflow_dispatch` only. The PR-triggered copies survive only on
    stale local branches (`codex/capability-platform` et al.) that are not the fork's
    CI surface. Tradeoff: image builds are manual-only until the dedicated validation
    runner (§2) exists.
  - `test.yaml`: GitHub-hosted `ubuntu-latest` (pytest, CodeQL, editorconfig) — still
    PR-triggered, fine (no self-hosted labels, no secrets beyond codecov).
  - `opencv-cuda-artifact.yml`: self-hosted gpu label, but dispatch-only on main.
  - `publish-comfyui-node.yaml`, `release.yaml`: GitHub-hosted.
- **Known breaking-change hot spots** (from the session that triggered this task)
  **[fact]**: transformers 5.x majors, nvidia docker deps
  (cuda/cudnn/tensorrt pins in `Dockerfile.base`), Next 16 in the `ui/` frontend
  (`Dockerfile` runs `npm run build`; main already carries a
  "point Dockerfile and release workflow at the Next 16 export" fix — its CI runs were
  still **queued** at discovery time, i.e. no green image-build proof exists yet).
  **[fact]** The dependabot-driven bumps landed on **main**: PR #33 moved
  `docker/requirements.live-runner.txt` to `transformers==5.27.1` (+ accelerate 1.16.0,
  diffusers 0.43.0), with the `Qwen3VLModel` import-path risk under transformers 5.x
  explicitly flagged for image-build verification and **full CUDA image builds never
  run**. The local `codex/capability-platform` checkout still shows the old pins
  (diffusers 0.39.0 / transformers 4.57.3) — the branch predates those merges, which is
  exactly the drift class this pipeline exists to catch.

### 1.4 What "the engine" is

Three candidates were checked; in this context the answer is layered:

1. **[fact]** For comfystream workers, the thing that compiles is the **TensorRT engine
   build**: `src/comfystream/scripts/build_trt.py` + `configs/build_targets.yaml`
   compile ONNX → TensorRT engines (e.g. sd-turbo via
   `ComfyUI-StreamDiffusion/scripts/build_tensorrt_engines.py`). This is GPU-bound and
   the most breakage-prone step when CUDA/TensorRT/torch pins move.
2. **[fact]** The network "engine" is **livepeer-builder-core** (Python, the paid job
   engine) in front of go-livepeer orchestrators (`ai1`/`ai3`/`hky.eliteencoder.net:8936`)
   — per `pymthouse/HANDOVER-inference-gateway-router.md` and the capability-platform
   docs ("The gateway continues to dispatch through Builder Engine/orchestrators").
   Comfystream runners register against the orchestrator with `--orchestrator` /
   `--orchSecret` (see `docker-compose.live-runner.yml`).
3. **[fact]** `inference-gateway` (Python) sits in front for the PymtHouse router; it is
   not needed to validate a worker image.

**Design decision:** the validation pipeline's "engine compile" stage = the TensorRT
engine build (1). Registration with the live orchestrator is a separate, optional,
owner-gated stage — validating an image should not mutate the production network.

### 1.5 Smallest viable end-to-end job

Candidates, smallest first:

1. **Health/readiness only** — container up, ComfyUI :8188 answering, CUDA visible
   inside the container (`torch.cuda.is_available()`). Catches image/driver/CUDA
   breakage but not the inference path.
2. **Non-diffusion workflow** — `workflows/comfyui/` contains `sd15-tensorrt.json`
   (~6.7 KB graph, uses `test/example-512x512.png` which `Dockerfile.base` already
   copies into `/workspace/ComfyUI/input`). A plain (non-TensorRT) SD15 path plus a
   tiny custom-node graph (e.g. `invert-color-av-passthrough-api.json`-style, or a
   LoadImage→PreviewImage loop) exercises the full ComfyUI prompt/queue path with a
   ~2.7 GB model instead of the multi-GB FLUX/StreamDiffusion stack. **[assumption]**
   that a plain checkpoint workflow is the right floor; the exact workflow choice is
   open question Q6.
3. **Live-runner register + single-shot job** — closest to production, but registers a
   runner on the real orchestrator; keep out of the default pipeline (owner-only flag).

**Proposed smoke test:** start the worker container on eliteprd3 with the models volume
mounted → wait for ComfyUI readiness → submit a tiny workflow JSON (image in, image
out, 512×512 or smaller) via ComfyUI's `/prompt` API → poll `/history` → assert an
output file exists. Fallback ladder if no GPU/models are available: health-only mode.

---

## 2. Design A — protected runner + manual validation workflow on eliteprd3

### 2.1 Hardware ask for eliteprd3

- **[fact]** eliteprd3 already runs an RTX 4090 (24 GB) as `eliteprd3-4090a-flux-image`.
- **Ask:** that 4090 (or a second GPU of ≥16 GB VRAM, Ampere+) is dedicated to the
  validation runner, and the host has **≥100 GB free disk** for images + build cache
  (base image ~15–20 GB, worker ~2–5 GB incremental, Docker cache, one model set
  ~30–60 GB if not already present) and **≥32 GB RAM** for builds.
- Driver/CUDA: host driver must support CUDA 12.8 containers (≥570 recommended;
  550.x works with forward-compat only for older CUDA — **[assumption]** current driver
  version unverified, needs owner check).
- **[fact]** The README's tested baseline is RTX 4090 / driver 550.127 / CUDA 12.5 /
  torch 2.5.1 — the image pins moved to CUDA 12.8 / torch 2.8.0 since; that drift is
  exactly what this pipeline should catch.

### 2.2 Runner registration approach

**Recommendation: raw `actions runner` as a systemd service on eliteprd3, ephemeral,
with a dedicated label set — not platformctl.** Rationale: platformctl is a PaaS for
preview/production web releases (verified: its command surface is projects/deploy/
release/secret/db/domain); it has no runner-management concept. The DC norm for
long-lived GPU hosts is Docker/systemd (Portainer-managed stacks), so a systemd unit
matches how eliteprd3 is already operated.

Setup (owner/operator runs this on eliteprd3; tokens are repo-admin-created):

```bash
# On GitHub (repo admin, one-time): Settings → Actions → Runners → New runner
#   name: eliteprd3-validation   labels: [self-hosted, linux, x64, validation, gpu]
#   (ephemeral B recommended; group: default, or a restricted custom group)

# On eliteprd3 (as a non-root 'runner' user):
mkdir -p ~/actions-runner && cd ~/actions-runner
curl -o actions-runner-linux-x64-2.321.0.tar.gz -L \
  https://github.com/actions/runner/releases/download/v2.321.0/actions-runner-linux-x64-2.321.0.tar.gz
tar xzf actions-runner-linux-x64-2.321.0.tar.gz
./config.sh --url https://github.com/eliteprox/comfystream \
  --tokens <REG_TOKEN> --name eliteprd3-validation \
  --labels self-hosted,linux,x64,validation,gpu --ephemeral --unattended
sudo env PATH=$PATH ./svc.sh install runner && sudo ./svc.sh start
```

**Security gating (the important part):**

1. **Fork PRs must never reach this runner.** Today `docker.yaml` runs
   `[self-hosted, linux, gpu]` on every PR including fork PRs. Required changes
   (separate PR, owner-reviewed — out of scope for this round):
   - Add the `validation` label to the new runner and remove the generic `gpu`/`amd64`
     self-hosted labels from PR-triggered workflows, or restrict those workflows to
     `pull_request_target`-free trusted branches only.
   - Runner runs **ephemeral** (fresh container/VM per job where possible) and in a
     dedicated `runner` user account with no access to orchestrator secrets
     (`LIVEPEER_ORCH_SECRET`), fal keys, or Docker Hub push credentials except the
     scoped one below.
   - Docker group = root-equivalent: assume any code executed on the runner can read
     everything the runner user can. Hence: no long-lived secrets on the runner beyond
     a registry-scoped token injected per-run by Actions OIDC/secrets (secrets are only
     exposed to workflows the repo controls, and workflow_dispatch on a protected
     environment only exposes secrets after reviewer approval).
2. **Manual-only trigger:** the workflow is `workflow_dispatch` only, bound to a
   **protected environment `worker-validation`** with **required reviewer = repo owner
   (`eliteprox`)** and *no* deployment-branch restriction needed (dispatch only).
   Fork PRs cannot create `workflow_dispatch` runs (forks run their own copy of
   workflows only via `pull_request` events; dispatch requires write access), and the
   environment gate adds a human approval even if that changes.
   **[fact, 2026-12-30]** The general form of this gating is already in place for the
   existing image builds: fork main commit `7fdb6a93` made `docker.yaml` and
   `docker-streamdiffusion.yaml` dispatch-only, so untrusted PR code no longer reaches
   the self-hosted runners. The environment gate above adds the reviewer approval on
   top for the *new* validation workflow.
3. Environment protection also gives the owner an audit trail (who dispatched, which
   ref) and lets the run be cancelled before approval.

### 2.3 Workflow stages

```
dispatch(ref) ──▶ [approval: required reviewer] ──▶
  1. lint-and-meta        (fast, GitHub-hosted: ruff/pytest unit subset? optional)
  2. build-base          (eliteprd3 runner; buildx; cache-from GHCR :build-cache; push on --push mode only)
  3. build-worker        (FROM base digest; ui npm build — catches Next 16 breakage)
  4. trt-compile         (optional input: run build_trt / StreamDiffusion engine build inside the worker image)
  5. smoke-job           (docker run --gpus, mount models volume, ComfyUI readiness, tiny workflow via /prompt, assert output)
  6. report              (summary markdown: image digests, timings, job result; fail loudly)
```

Inputs (dispatch form): `ref` (default main), `push_images` (bool, default false —
build-and-test only; owner flips to publish), `trt_compile` (bool, default false),
`smoke_profile` (`health` | `tiny-image` | `sd15`, default `tiny-image`),
`base_image_tag` (optional pin for reproducibility).

### 2.4 Proposed workflow YAML skeleton

File: `.github/workflows/worker-validation.yml` (**not created yet** — this round is
plan-only).

```yaml
name: Worker validation (manual)

on:
  workflow_dispatch:                      # owner-only; no push/PR triggers
    inputs:
      push_images:
        description: "Push built images to the registry"
        type: boolean
        default: false
      trt_compile:
        description: "Run TensorRT engine build inside the image"
        type: boolean
        default: false
      smoke_profile:
        description: "health | tiny-image | sd15"
        type: choice
        options: [health, tiny-image, sd15]
        default: tiny-image
      base_image_tag:
        description: "Optional comfyui-base tag/digest to validate against"
        type: string
        default: ""

permissions:
  contents: read
  packages: write          # for GHCR if chosen (Q4)

concurrency:
  group: worker-validation
  cancel-in-progress: false   # never cancel a running validation mid-GPU-job

jobs:
  build:
    name: Build base + worker images
    runs-on: [self-hosted, linux, x64, validation]   # eliteprd3 only
    environment: worker-validation                    # required reviewer = owner
    timeout-minutes: 240
    outputs:
      base-digest: ${{ steps.build-base.outputs.digest }}
      worker-digest: ${{ steps.build-worker.outputs.digest }}
    steps:
      - uses: actions/checkout@v6
        with: { ref: ${{ inputs.base_image_tag || github.ref }} , fetch-depth: 0 }

      - uses: docker/setup-buildx-action@v3

      - name: Login to registry (scoped, per-run)
        if: ${{ inputs.push_images }}
        uses: docker/login-action@v3
        with:
          registry: ghcr.io            # or Docker Hub — see Q4
          username: ${{ github.repository_owner }}
          password: ${{ secrets.GITHUB_TOKEN }}   # GHCR: fine. Docker Hub: scoped PAT secret.

      - name: Build comfyui-base
        id: build-base
        uses: docker/build-push-action@v6
        with:
          context: .
          file: docker/Dockerfile.base
          build-args: |
            CACHEBUST=${{ github.run_id }}
            BASE_IMAGE=nvidia/cuda:12.8.1-devel-ubuntu22.04
          tags: ${{ github.repository_owner }}/comfyui-base:validation-${{ github.run_id }}
          outputs: type=docker,dest=/tmp/base.tar     # load locally; push only if requested
          cache-from: type=registry,ref=${{ github.repository_owner }}/comfyui-base:build-cache
          cache-to: type=registry,mode=max,ref=${{ github.repository_owner }}/comfyui-base:build-cache

      - name: Build worker image
        id: build-worker
        uses: docker/build-push-action@v6
        with:
          context: .
          file: docker/Dockerfile
          build-args: |
            BASE_IMAGE=${{ steps.build-base.outputs.ref || format('{0}/comfyui-base:validation-{1}', github.repository_owner, github.run_id) }}
          tags: ${{ github.repository_owner }}/comfystream:validation-${{ github.run_id }}
          load: true
          cache-from: type=registry,ref=${{ github.repository }}:build-cache
          cache-to: type=registry,mode=max,ref=${{ github.repository }}:build-cache

  trt-compile:
    name: TensorRT engine compile
    needs: build
    if: ${{ inputs.trt_compile }}
    runs-on: [self-hosted, linux, x64, validation]
    environment: worker-validation
    timeout-minutes: 240
    steps:
      - uses: actions/checkout@v6
      - name: Build TRT engines inside worker image
        run: |
          docker run --rm --gpus all \
            -v /livepeer/ai/data/models:/workspace/ComfyUI/models:ro \
            ${{ github.repository_owner }}/comfystream:validation-${{ github.run_id }} \
            conda run -n comfystream --cwd /workspace/comfystream \
            python src/comfystream/scripts/build_trt.py --help >/dev/null  # stage skeleton:
          # TODO(owner): wire the real command from configs/build_targets.yaml once the
          # exact invocation on this image is confirmed (Q6).

  smoke:
    name: Smoke job against running worker
    needs: build
    runs-on: [self-hosted, linux, x64, validation]
    environment: worker-validation
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v6
      - name: Start worker with models mounted
        run: |
          docker run -d --name validation-worker --gpus all \
            -v /livepeer/ai/data/models:/workspace/ComfyUI/models:ro \
            -p 127.0.0.1:18188:8188 \
            ${{ github.repository_owner }}/comfystream:validation-${{ github.run_id }} \
            python /workspace/ComfyUI/main.py --listen 0.0.0.0 --port 8188
          # NOTE: entrypoint of the worker image is the BYOC server; for the smoke test we
          # want plain ComfyUI. Exact override confirmed in implementation (Q6).
      - name: Wait for ComfyUI readiness
        run: |
          for i in $(seq 1 120); do
            curl -fsS http://127.0.0.1:18188/system_stats >/dev/null && exit 0
            sleep 5
          done
          docker logs validation-worker; exit 1
      - name: Run tiny workflow job
        if: ${{ inputs.smoke_profile != 'health' }}
        run: |
          # POST workflows/comfyui/<tiny>.json (input = test/example-512x512.png, already
          # baked into the image at /workspace/ComfyUI/input) to /prompt, poll /history,
          # assert output image exists. Script: scripts/ci/smoke_job.py (new, small).
          python3 scripts/ci/smoke_job.py --url http://127.0.0.1:18188 \
            --workflow workflows/comfyui/SD15_Tiny.json --profile "${{ inputs.smoke_profile }}"
      - name: Cleanup
        if: always()
        run: docker rm -f validation-worker || true

  report:
    name: Report
    needs: [build, smoke]
    if: always()
    runs-on: [self-hosted, linux, x64, validation]
    environment: worker-validation
    steps:
      - name: Write job summary
        run: |
          {
            echo "## Worker validation ${GITHUB_RUN_ID}"
            echo "- ref: ${GITHUB_REF} / ${{ github.event.inputs.base_image_tag || github.sha }}"
            echo "- base digest: ${{ needs.build.outputs.base-digest }}"
            echo "- worker digest: ${{ needs.build.outputs.worker-digest }}"
            echo "- result: ${{ needs.smoke.result }}"
          } >> "$GITHUB_STEP_SUMMARY"
```

**Explicitly not in the default pipeline:** registration with the live orchestrator
(`--orchestrator=…`) or any paid network job. That stays an owner-run, separate step.

---

## 3. Sequencing

| # | Step | Who | Blocked by |
| --- | --- | --- | --- |
| 1 | Owner answers open questions (§5) | owner | — (partially answered 2026-12-30: Q2/Q5/Q7/Q9 resolved; Q1/Q3/Q4/Q6/Q8 open) |
| 2 | Access path to eliteprd3: `hickory-dc` WireGuard is **up on this box**; remaining: owner enables SSH on eliteprd3 (192.168.1.177) and authorizes a local key | owner + agent | — (in progress) |
| 3 | Hardware/disk/driver audit on eliteprd3 (GPU free? disk? driver version?) | agent w/ access | 2 |
| 4 | Register ephemeral runner `eliteprd3-validation` with labels `validation,gpu`; systemd service | agent | 3 |
| 5 | Create protected environment `worker-validation` (required reviewer: `eliteprox`); scoped registry credential | repo admin | — |
| 6 | Land `.github/workflows/worker-validation.yml` (from §2.4 skeleton, after Q&A) + `scripts/ci/smoke_job.py` | agent, after owner review | 1, 5 |
| 7 | ~~Hardening PR: stop fork-PR code on self-hosted DC runners~~ **DONE** — fork main commit `7fdb6a93` made both docker workflows `workflow_dispatch`-only (verified 2026-12-30) | — | — |
| 8 | First manual validation run on `main`; fix whatever it catches (transformers 5.x, Next 16, cuda pins) | agent + owner | 4, 6 |
| 9 | Design B (devpi on dedicated x86 host) per §4 — host choice pending (Q8) | owner/operator | Q8 |
| 10 | Point Dockerfiles/CI at the PyPI server (pip.conf / `PIP_INDEX_URL` build-arg) | agent | 9 |

Steps 4–8 are the critical path for Goal 1. Design B is independent and can proceed in
parallel once Q7–Q9 are answered.

---

## 4. Design B — PyPI/cache server (owner says `eliteprd5-7`)

### 4.1 What eliteprd5-7 actually offers — and the mismatch

**[fact]** eliteprd5/6/7 are ARM64 Rock 5B machines: 4× Cortex-A76 vCPUs, 8 GiB RAM per
host, 112 GiB sparse NVMe per K3s VM, carrying the 3-node etcd/K3s cluster for the
Hickory platform (plus SeaweedFS S3 on 6/7). **They are not storage servers and have
no spare capacity to burn on a full PyPI mirror** — a complete PyPI mirror is
multi-terabyte, and even a torch/CUDA-focused subset mirror would eat the 112 GiB
disks that the platform's backups and etcd rely on. Running it there also puts
cache-miss CPU load (TLS, zip repacking) on the same cores that run the production
control plane.

**[fact]** SeaweedFS S3 exists on eliteprd7 with a 512 GiB volume (`/srv/hickory-backups`)
and a 512 GiB replica on eliteprd6 — but those buckets are for PostgreSQL/WAL and
OpenBao snapshots, not general cache.

### 4.2 Recommendation

**RESOLVED (owner, 2026-12-30): devpi on a dedicated x86 host in the DC.**
eliteprd5-7 stay as-is — they remain the K3s/etcd control plane and SeaweedFS
backup hosts; nothing PyPI-related is deployed there. The remaining choice is
*which* x86 host (an eliteprd1-class worker with spare disk, or a new VM) — folded
into Q8.

Rationale for devpi over the alternatives (kept from the original analysis):

| Option | Verdict |
| ---|---|
| **devpi** (recommended) | Single Python package; native upstream caching proxy (`--mirror-url https://pypi.org`), private indexes with auth, hardlink-dedup storage, simple systemd/Docker deploy, works on ARM64 too. Covers both "fast cache" and "private index for pinned wheels" (e.g. the comfystream lock files). |
| `pypiserver` + rsync mirror | Mirror sync of full PyPI is TB-scale and the rsync of PyPI is no longer officially supported well; maintenance burden high. Only sensible as a *subset* mirror, which devpi's cache achieves lazily and better. |
| Artifactory/RepoZ | Heavier (JVM, licenses for Artifactory OSS features, big RAM floor) — wrong fit for 8 GiB ARM hosts and overkill for one team. RepoZ (Python) is closer but adds little over devpi here. |
| nginx + rsync | Same mirror problem; no private-index/auth story. |

### 4.3 Sizing (torch/CUDA wheels)

**[fact, from repo locks]** comfystream pins `torch==2.8.0`, `transformers` 4.57.3
(live-runner) / 5.22.1 (chat lock), plus nvidia cuda libs via cu128 wheels, TensorRT
10.12 wheel, cudnn 9.8, opencv-cuda, and the `nvidia/cuda:12.8.1-devel-ubuntu22.04`
base (~8–9 GB compressed).

Storage estimate for a **caching** devpi (lazy, only what is actually pulled):

- torch 2.8.0 cu128 wheel: ~750 MB–2.5 GB depending on variant; the full
  `nvidia-*` cuda dependency set for a cu128 torch install: **~4–6 GB**.
- One full comfystream worker dependency set (base image layers included as wheels):
  **~8–12 GB** per distinct pin combination.
- Three lock files (linux, media, chat) + live-runner + frequent dependabot churn:
  expect **5–15 distinct heavy pin-sets per quarter**.

**Sizing ask: 500 GB NVMe minimum, 1 TB recommended** (cache + private index + growth +
headroom for a future torch 3.x/CUDA 13 generation). That is 5–9× what one Rock 5B VM
has — hence the dedicated-host recommendation. devpi's hardlink dedup keeps the
effective number well below naive sums.

### 4.4 How consumers point at it

- **Dockerfiles / CI:** pass a build-arg and set pip config inside the image build:

  ```Dockerfile
  ARG PIP_INDEX_URL=https://pypi.org/simple
  ENV PIP_INDEX_URL=${PIP_INDEX_URL} PIP_TRUSTED_HOST=pypi.internal.eliteencoder.net
  ```

  and in CI: `docker build --build-arg PIP_INDEX_URL=http://pypi.internal.eliteencoder.net/root/pypi/+simple/ …`
  (devpi's per-index simple URL). Default stays public PyPI so external contributors
  and GitHub-hosted jobs are unaffected.
- **GitLab (git.eliteencoder.net) and platformctl-managed dev environments:** the
  platform builder VM on eliteprd4 currently has *egress-restricted* builds; a LAN
  devpi gives it a fast, allow-listed dependency source. For platformctl projects,
  expose the index as a documented internal URL; per-project pip config via the
  project's build settings (`platformctl settings set`), not by mutating the base
  images.
- **HuggingFace models** are a separate channel (the models volume, §1.3) — devpi does
  not cover them; note for Q5/Q6.

### 4.5 Security

- Bind to the private LAN (`192.168.1.x`) only; no WAN listener. Consumers inside the
  DC and via WireGuard `hickory-dc` only.
- Caching proxy: anonymous read is fine inside the DC.
- Private index (if used for pinned/internal wheels): devpi user auth + TLS via the
  platform's existing cert path; credentials in OpenBao (`platform/` mount) like other
  platform secrets. **[fact]** OpenBao is already the platform's secret store.
- Upstream egress: the devpi host needs outbound 443 to pypi.org/files.pythonhosted.org
  (and the nvidia/tensorrt download hosts if those wheels get cached).

---

## 5. Open questions for the owner

**Owner decisions received 2026-12-30** (second round). Resolved questions are marked;
remaining ones stay open.

1. **Q1 — eliteprd3 GPU/driver: OPEN.** Is the 4090 on eliteprd3 free for a validation
   runner, and what is the host driver version (must run CUDA 12.8 containers)? If the
   4090 must keep serving `eliteprd3-4090a-flux-image`, do we get a second ≥16 GB GPU
   or accept time-shared runs?
2. **Q2 — Access path: RESOLVED (owner: set up agent access; status: in progress).**
   The owner chose agent WireGuard access. Live findings from this round (§1.2 update):
   the `hickory-dc` WireGuard tunnel is **already up on this box** (192.168.5.7/32,
   peer 38.64.28.233:51820, handshake current), and DC DNS resolves `eliteprd3` →
   **192.168.1.177**. But **port 22 on eliteprd3 times out** from through the tunnel
   (8936 is open; 7216 refused), while eliteprd1 (.176), eliteprd2 (.222) and the
   eliteprd5/6/7 K3s VMs (.86/.87/.88) all answer :22. No local key is accepted by
   any of them yet. **Needs owner:** open/enable SSH on eliteprd3 (firewall or
   sshd) and authorize one of this box's keys (e.g. `id_ed25519`
   `SHA256:FDalH6uC+XogT6IpWM5TFYIOmfqEdUJtMdDnzk+0EWk` or `id_rsa.key`
   `SHA256:rSlwJrc2w4aPur1dMwBXnsE3OZH02F5U7Gxhx+TSY48`) for the `elite` user.
3. **Q3 — platformctl vs systemd for the runner: OPEN** (recommendation stands: raw
   systemd; platformctl has no runner concept).
4. **Q4 — Registry: OPEN.** GHCR vs Docker Hub for validation artifacts.
   Recommendation stands: GHCR for validation, Docker Hub for releases.
5. **Q5 — Models layer: RESOLVED.** Owner confirmed **host bind-mount volumes are
   correct**; the runner mounts `/livepeer/ai/data/models`. No model-layer image and
   no smoke-time download needed; the workflow skeleton in §2.4 already mounts that
   path read-only.
6. **Q6 — Smoke job shape: OPEN** (plain ComfyUI + tiny workflow via `/prompt` vs
   live-runner/BYOC; TRT stage scope).
7. **Q7 — PyPI host: RESOLVED.** Owner approved a **dedicated x86 host** for devpi.
   eliteprd5-7 stay as-is (K3s control plane); Design B §4 is updated accordingly.
   Remaining sub-question: *which* x86 host (eliteprd1-class or a new VM) — folded
   into Q8.
8. **Q8 — Storage size / host choice: OPEN.** 500 GB vs 1 TB for the devpi cache;
   which x86 host carries it; SeaweedFS S3 as backing store is not recommended
   (devpi does not speak S3 natively).
9. **Q9 — Hardening: RESOLVED (done, ahead of schedule).** The owner approved doing
   the hardening first. Verified this round: fork `main` **already carries the
   fix** — commit `7fdb6a93` ("ci: make the docker image builds manual workflows",
   2026-12-28) reduced `docker.yaml` and `docker-streamdiffusion.yaml` to
   `workflow_dispatch` only, so fork-PR code no longer triggers the self-hosted DC
   runners. `opencv-cuda-artifact.yml` was already dispatch-only on main. The old
   PR-triggered copies live only on the stale `codex/capability-platform` branch,
   which is never pushed to the fork's CI. No new PR was needed; tradeoff note:
   image builds are now manual-only until the dedicated validation runner exists
   (§3 step 4 onward), which is acceptable per the owner's guidance.

---

## Appendix — discovery sources

- `hickory-platform/infra/hickory/OPERATIONS.md` (eliteprd5/6/7 specs, K3s, SeaweedFS,
  builder VM, WireGuard access model).
- `chatlpt-sample-enterprise-app/docs/references/orchestrators.md` (eliteprd3 = RTX
  4090 on `ai3.eliteencoder.net:8936`).
- Prior agent transcripts (builder-core project): eliteprd1 capacity groups,
  eliteprd2/3 unreachable-from-dev-box finding, Portainer environment ids,
  transformers 5.x / Next 16 breakage context.
- `pymthouse/HANDOVER-inference-gateway-router.md` (engine/orchestrator/gateway
  relationship).
- Repo files: `docker/Dockerfile.base`, `docker/Dockerfile`, `docker/Dockerfile.live-runner`,
  `docker-compose.live-runner.yml`, `.github/workflows/*`, `configs/build_targets.yaml`,
  `src/comfystream/scripts/{build_trt,setup_models}.py`, `requirements-linux*.lock`,
  `docker/requirements.live-runner.txt`, `docs/capability-platform.md`, README.
- Live checks this round: `platformctl whoami/projects` (authenticated, 12 projects),
  `ip addr` (10.10.8.61, no hickory-dc), TCP probes to 38.64.28.233:22/:7216 (filtered/
  timeout), `gh run list` on the fork (main CI queued, no green image build yet).
- **Second round (2026-12-30, owner decisions):** `wg show` (hickory-dc up,
  192.168.5.7/32, peer 38.64.28.233:51820, handshake current), DC DNS via 192.168.5.1
  (eliteprd1=.176, eliteprd2=.222, eliteprd3=.177), port probes through the tunnel
  (.86/.87/.88:22 and .176/.222:22 open; **eliteprd3 .177:22 timeout, :7216 refused,
  :8936 open**), key attempts (id_ed25519, id_rsa.key, rock5b-cluster.key,
  eliteencoder-nc.key — all publickey-denied where :22 answers), and
  `git log fork-owner/main` verifying commit `7fdb6a93` (docker workflows
  dispatch-only) already on the fork's main.