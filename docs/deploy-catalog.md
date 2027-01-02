# Deploy the catalog runner

One container, `comfystream-catalog`, serves five apps: `text-to-image`, `image-edit`,
`transcription`, `music` and `image-to-3d` ([what it does](capability-platform.md)). It runs on
the orchestrator's host. All five are offline while the container is replaced.

One commit gives the image. Keep host settings local. `REV` is that full commit.

## 1. The documents

Each app serves its own OpenAPI document, on the runner's own domain, at its control-plane
route `GET /catalog/{app}/openapi.json` — a free GET that is never a metered inference call.
No separate host publishes documents. The exact bytes are in `website/schemas/`; regenerate them
and the digest manifest with `python scripts/write_schemas.py` after changing a document, and see
[what a runner advertises](voice-agent.md#advertise-the-openapi-document) for the address
clients reach.

## 2. Build

On the host, in a clean checkout of `REV`. The base is the image that the last catalog build
record names (`base_image_id`).

```sh
python3 scripts/build_capability_runtime.py --role catalog --base-image <base_image_id> \
  --tag "comfystream-catalog:$REV" --record "catalog-build-$REV.json"
```

## 3. Render the deployment file

Copy `deploy/examples/catalog.json` to a local `deploy/catalog/<host>.json`. Replace all sample app names, runner IDs, capacity groups and prices before deployment. The script adds the image from the build record and each app's `openapi_url` from `--public-url`, the https origin the orchestrator proxies this runner at. It never writes
over a file, because the running container has the old one mounted.

```sh
python3 scripts/render_catalog_deployment.py --settings deploy/catalog/<host>.json \
  --record "catalog-build-$REV.json" --public-url "https://<orchestrator-domain>" \
  --output "<config folder>/catalog-$REV.json"
```

Compare it with the file in use: only `image` and the five `openapi_url` values may differ.
A price may be written as a number in one and as text in the other. The rendered `openapi_url`
is what the runner registers in discovery, and discovery's `openapi_url` is the authoritative
address clients read; the renderer's https check is a basic sanity check on `--public-url`,
not a validator of URL shape.

## 4. Replace the container

1. Save the discovery list, and wait until `capacity_used` is 0 for all five apps. Don't interrupt
   a paid job.
2. Take the private inspection snapshot that `scripts/replace_capability_runner.py` needs. In it,
   point the deployment file's mount at the new file. The snapshot contains credentials: keep it
   on the host, mode 0600.
3. Run the script with a plan that sets `COMFYSTREAM_RUNTIME_IMAGE` to the new file's `image`, and
   `health_url` to `http://127.0.0.1:8993/healthz`. It keeps the old container, stopped, as
   `comfystream-catalog-rollback-<time>`, and puts it back if the new one isn't healthy in two
   minutes.

## 5. Check

1. Discovery lists the five apps with the same names, prices and capacity as before. Each has an
   `openapi_url` on its own domain, which opens without signing in and whose bytes match the
   sha256 in `website/schemas/manifest.json`.
2. The other apps on the orchestrator haven't changed.
3. Two pictures in a row work, asked for on the host at
   `http://127.0.0.1:8993/catalog/flux-image/v1/images/generations`. Such a call costs nothing. The
   health check doesn't load a model, so only this shows that one fits in graphics memory.

## Roll back

Stop the new container and rename it, give the kept one its old name and restart policy, and
start it. It still has its own deployment file mounted. Then repeat step 5; an older image may
advertise no documents.
