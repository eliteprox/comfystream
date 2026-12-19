# Deploy the catalog runner

One container, `comfystream-catalog`, serves five apps: `text-to-image`, `image-edit`,
`transcription`, `music` and `image-to-3d` ([what it does](capability-platform.md)). It runs on
the orchestrator's host. All five are offline while the container is replaced.

One commit gives the image and published documents. Keep host settings local. `REV` is that full commit.

## 1. Publish the documents

Each app advertises its OpenAPI document from the release `openapi-REV`. If there is none, push
the tag and wait for the `Publish OpenAPI documents` workflow:

```sh
git tag "openapi-$REV" "$REV" && git push origin "openapi-$REV"
```

## 2. Build

On the host, in a clean checkout of `REV`. The base is the image that the last catalog build
record names (`base_image_id`).

```sh
python3 scripts/build_capability_runtime.py --role catalog --base-image <base_image_id> \
  --tag "comfystream-catalog:$REV" --record "catalog-build-$REV.json"
```

## 3. Render the deployment file

Copy `deploy/examples/catalog.json` to a local `deploy/catalog/<host>.json`. Replace all sample app names, runner IDs, capacity groups and prices before deployment. The script adds the image and the document links from the build record. It never writes
over a file, because the running container has the old one mounted.

```sh
python3 scripts/render_catalog_deployment.py --settings deploy/catalog/<host>.json \
  --record "catalog-build-$REV.json" --output "<config folder>/catalog-$REV.json"
```

Compare it with the file in use: only `image` and the five `openapi_url` values may differ.
A price may be written as a number in one and as text in the other.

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
   `openapi_url` in the release `openapi-REV`, which opens without signing in.
2. The other apps on the orchestrator haven't changed.
3. Two pictures in a row work, asked for on the host at
   `http://127.0.0.1:8993/catalog/flux-image/v1/images/generations`. Such a call costs nothing. The
   health check doesn't load a model, so only this shows that one fits in graphics memory.

## Roll back

Stop the new container and rename it, give the kept one its old name and restart policy, and
start it. It still has its own deployment file mounted. Then repeat step 5; an older image may
advertise no documents.
