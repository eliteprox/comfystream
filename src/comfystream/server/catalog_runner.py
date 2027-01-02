"""Synchronous Livepeer catalog runner; inference stays in CapabilityClient."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import traceback
from decimal import Decimal
from pathlib import Path

from aiohttp import web
from jsonschema import ValidationError

from comfystream.capability_client import (
    CapacityUnavailable,
    build_clients,
    parse_gpus,
)
from comfystream.openapi.canonical import document_bytes
from comfystream.openapi.catalog import PATHS, SPEECH_FORMATS, VERSION, catalog_document
from comfystream.openapi.common import openapi_link
from comfystream.server import speech_encoding

log = logging.getLogger("comfystream.catalog")

REQUIRED = {"app", "runner_id", "price"}
DEFAULT_CAPABILITIES = (
    "flux-image",
    "birefnet",
    "whisper",
    "ace-music",
    "triposr",
    "qwen-customvoice",
)
# Catalog operation, registry profile, registry operationId. The envelope states each path, so a
# gateway needs no registry lookup to call it.
PROFILES = {
    "images_generations": (
        "openai.images.v1",
        "images",
    ),
    "audio_transcriptions": (
        "openai.transcriptions.v1",
        "transcriptions",
    ),
    "audio_speech": (
        "openai.speech.v1",
        "speech",
    ),
    "image_transformations": (
        "comfystream.image-transformations.v1",
        "image_transformations",
    ),
    "music_generations": (
        "comfystream.music.v1",
        "music_generations",
    ),
    "meshes_generations": (
        "comfystream.meshes.v1",
        "meshes_generations",
    ),
}


class ModelFailed(RuntimeError):
    """The model failed on a request that had passed every check: never the caller's fault."""


def failed_at(error):
    """Where an error was raised, in the worker when it came from there. Never its text."""
    worker = error.__cause__
    trace = str(worker) if worker else "".join(traceback.format_tb(error.__traceback__))
    frames = re.findall(r'^  File "(.+)", line (\d+)', trace, re.MULTILINE)
    return ":".join(frames[-1]) if frames else "unknown"


async def run_model(client, name, inputs):
    """Run an accepted request, so that no error in it can pass for a refused one."""
    try:
        return await client.execute(name, inputs, timeout=600)
    except (CapacityUnavailable, TimeoutError):
        raise
    except Exception as error:
        # An error's text can quote the request, which is customer data.
        log.error("%s failed: %s at %s", name, type(error).__name__, failed_at(error))
        raise ModelFailed(name) from error


def deployment_revision(image, profile, model):
    """SPEC recipe: pinned image, model source and revision, and the profile."""
    obj = {
        "images": [image],
        "model": {"revision": model.get("revision"), "source": model["source"]},
        "profiles": [profile],
        "settings": {},
    }
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def declarations(client, config):
    """Validate all operator configuration before advertising any model."""
    if set(config) != {"image", "capacity_group", "models"}:
        raise ValueError("Unexpected deployment configuration")
    if not re.fullmatch(r".+@sha256:[0-9a-f]{64}", config["image"]):
        raise ValueError("An immutable image digest is required")
    group = config["capacity_group"]
    if not isinstance(group, str) or not 1 <= len(group) <= 64:
        raise ValueError("A shared capacity identity is required")
    result = {}
    for name, settings in config["models"].items():
        if name not in DEFAULT_CAPABILITIES or not (
            REQUIRED <= set(settings) <= REQUIRED | {"openapi_url"}
        ):
            raise ValueError("Unsupported model deployment")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", settings["runner_id"]):
            raise ValueError("Invalid runner identity")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", settings["app"]):
            raise ValueError("Invalid application identity")
        price = Decimal(str(settings["price"]))
        if not price.is_finite() or price <= 0:
            raise ValueError("An explicit positive fixed price is required")
        # Basic sanity check only: the registered openapi_url is the authoritative
        # address discovery reports and clients read (see openapi.common.openapi_link).
        openapi_link(settings.get("openapi_url", ""))
        spec = client.catalog[name]
        operation = spec.document["operation"]
        path, (profile, endpoint) = PATHS[operation], PROFILES[operation]
        source = spec.document["model"]["source"]
        model = {"name": source, "source": "hf:" + source}
        revision = spec.document["model"].get("revision")
        if isinstance(revision, str) and revision:
            model["revision"] = revision
        digest = config["image"].rsplit("@", 1)[1]
        metadata = {
            "runner_contract": 1,
            "deployment_revision": deployment_revision(config["image"], profile, model),
            "model": model,
            "endpoints": {endpoint: {"profile": profile, "path": path, "method": "POST"}},
            "runtime": {"image": digest},
            "capacity_group": {"id": group, "slots": 1},
        }
        encoded = json.dumps(metadata, separators=(",", ":"))
        if len(encoded.encode()) > 1024:
            raise ValueError("Registration metadata exceeds 1024 bytes")
        result[name] = (settings, spec, path, encoded)
    if not result or len({r[0]["runner_id"] for r in result.values()}) != len(result):
        raise ValueError("Nonempty deployment and unique runner identities required")
    if len({r[0]["app"] for r in result.values()}) != len(result):
        raise ValueError("Each model requires its own application identity")
    return result


def mount(
    app: web.Application, client, config, *, orchestrator, secret, runner_url, register_fn=None
):
    """Serve the catalog routes, registrations and lifecycle inside ``app``.

    The combined runner mounts the catalog beside its live surface on one
    port; ``create_app`` keeps the standalone catalog server's behavior.
    """
    entries = declarations(client, config)
    if not runner_url.startswith("http://127.0.0.1:"):
        raise ValueError("This runner must share the orchestrator host and use loopback")
    registrations = []

    @web.middleware
    async def unknown_route(request, handler):
        try:
            return await handler(request)
        except (web.HTTPNotFound, web.HTTPMethodNotAllowed) as exc:
            parts = request.path.split("/", 3)
            if len(parts) > 2 and parts[1] == "catalog" and parts[2] in entries:
                sent = "/" + (parts[3] if len(parts) > 3 else "")
                message = f"Invalid URL ({request.method} {sent}); use POST {entries[parts[2]][2]}"
            else:
                message = f"Invalid URL ({request.method} {request.path})"
            return web.json_response(
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": message,
                        "param": None,
                        "code": "unknown_url",
                    }
                },
                status=exc.status,
            )

    app.middlewares.append(unknown_route)

    async def lifecycle(app):
        try:
            await client.validate_capabilities(list(entries))
            register = register_fn
            if register is None:
                from livepeer_gateway.live_runner import register_runner

                register = register_runner
            for name, (settings, spec, path, metadata) in entries.items():
                registration = await register(
                    orchestrator,
                    secret=secret,
                    runner_url=runner_url.rstrip("/") + "/catalog/" + name,
                    app=settings["app"],
                    runner_id=settings["runner_id"],
                    mode="single-shot",
                    capacity=1,
                    price=settings["price"],
                    currency="usd",
                    unit="fixed",
                    metadata=metadata,
                    version="inference.runner.v2",
                    **openapi_link(settings.get("openapi_url", "")),
                )
                registrations.append(registration)
            yield
        finally:
            for registration in reversed(registrations):
                try:
                    await registration.close()
                except Exception:
                    pass
            await client.close()

    app.cleanup_ctx.append(lifecycle)

    def handler(name, spec):
        async def execute(request):
            staging = None
            output_directories = set()
            try:
                if (
                    request.query
                    or request.headers.get("Content-Encoding", "identity") != "identity"
                ):
                    raise ValueError()
                staging = Path(tempfile.mkdtemp(prefix="upload_", dir=client.input_dir))
                inputs = {}
                if request.content_type == "multipart/form-data":
                    reader = await request.multipart()
                    size = 0
                    async for part in reader:
                        key = part.name
                        if not key or key in inputs or len(inputs) >= 32:
                            raise ValueError()
                        data = bytearray()
                        while chunk := await part.read_chunk():
                            size += len(chunk)
                            if size > 32 * 1024 * 1024:
                                raise web.HTTPRequestEntityTooLarge(
                                    max_size=32 * 1024 * 1024, actual_size=size
                                )
                            data.extend(chunk)
                        if key in {"file", "image"}:
                            suffix = ".wav" if name == "whisper" else ".png"
                            target = staging / ("media" + suffix)
                            target.write_bytes(data)
                            inputs[key] = str(target.relative_to(Path(client.input_dir)))
                        else:
                            inputs[key] = data.decode("utf-8")
                elif request.content_type == "application/json":

                    def pairs(items):
                        value = {}
                        for key, item in items:
                            if key in value:
                                raise ValueError()
                            value[key] = item
                        return value

                    inputs = json.loads(await request.read(), object_pairs_hook=pairs)
                    if not isinstance(inputs, dict):
                        raise ValueError()
                    for key in ("image", "file"):
                        if key in inputs:
                            # Never accept URLs or worker filesystem paths.
                            value = inputs[key]
                            if not isinstance(value, str) or not value.startswith("data:"):
                                raise ValueError()
                            header, encoded = value.split(",", 1)
                            if not header.endswith(";base64"):
                                raise ValueError()
                            data = base64.b64decode(encoded, validate=True)
                            target = staging / ("media.wav" if name == "whisper" else "media.png")
                            target.write_bytes(data)
                            inputs[key] = str(target.relative_to(Path(client.input_dir)))
                else:
                    raise web.HTTPUnsupportedMediaType()
                if inputs.pop("model", None) != spec.document["model"]["source"]:
                    raise ValueError()
                if name == "whisper":
                    if "audio" in inputs:
                        raise ValueError()
                    inputs["audio"] = inputs.pop("file")
                    if inputs.pop("response_format", "json") != "json":
                        raise ValueError()
                if name in {"flux-image", "birefnet"}:
                    count = inputs.pop("n", 1)
                    if (
                        not (
                            type(count) is int
                            and count == 1
                            or request.content_type == "multipart/form-data"
                            and count == "1"
                        )
                        or inputs.pop("response_format", "b64_json") != "b64_json"
                    ):
                        raise ValueError()
                    if name == "flux-image" and "size" in inputs:
                        width, height = inputs.pop("size").split("x")
                        if "width" in inputs or "height" in inputs:
                            raise ValueError()
                        inputs.update(width=int(width), height=int(height))
                response_format = "mp3"
                wav_bytes = b""
                if name == "qwen-customvoice":
                    # The caller names the format; the model always synthesizes a WAV, and the
                    # bytes are encoded on the way out.
                    response_format = inputs.pop("response_format", "mp3")
                    if not isinstance(response_format, str) or response_format not in (
                        speech_encoding.SUPPORTED
                    ):
                        raise ValueError()
                spec.validate(inputs)
                result = await run_model(client, name, inputs)
                artifacts = []
                for artifact in result.get("artifacts", []):
                    path = Path(artifact["path"]).resolve()
                    root = Path(client.output_dir).resolve()
                    if (
                        not path.is_relative_to(root)
                        or path.parent.parent != root
                        or not path.parent.name.startswith("request_")
                    ):
                        raise RuntimeError("Invalid artifact location")
                    output_directories.add(path.parent)
                    if path.stat().st_size > 64 * 1024 * 1024:
                        raise RuntimeError("Output limit exceeded")
                    if name == "qwen-customvoice":
                        wav_bytes = path.read_bytes()
                    artifacts.append(
                        {
                            "b64_json": base64.b64encode(path.read_bytes()).decode(),
                            "media_type": artifact["media_type"],
                        }
                    )
                if name == "whisper":
                    return web.json_response({"text": result["text"]})
                if name == "qwen-customvoice":
                    # The profile answers with audio bytes, not JSON.
                    if len(artifacts) != 1:
                        raise RuntimeError("Expected one speech artifact")
                    encoded, ctype = speech_encoding.encode(wav_bytes, response_format)
                    return web.Response(body=encoded, content_type=ctype)
                if name in {"flux-image", "birefnet"}:
                    return web.json_response(
                        {
                            "created": int(time.time()),
                            "data": [{"b64_json": a["b64_json"]} for a in artifacts],
                        }
                    )
                return web.json_response(
                    {
                        "created": int(time.time()),
                        "model": spec.document["model"]["source"],
                        "data": artifacts,
                    }
                )
            except (ValueError, TypeError, KeyError, ValidationError, binascii.Error):
                return web.json_response(
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "message": "Unsupported or invalid input",
                        }
                    },
                    status=400,
                )
            except CapacityUnavailable:
                return web.json_response(
                    {"error": {"type": "api_error", "message": "Capacity unavailable"}}, status=503
                )
            except TimeoutError:
                return web.json_response(
                    {"error": {"type": "timeout_error", "message": "Execution deadline exceeded"}},
                    status=504,
                )
            except web.HTTPException:
                raise
            except asyncio.CancelledError:
                raise
            except Exception:
                return web.json_response(
                    {"error": {"type": "api_error", "message": "Model execution failed"}},
                    status=502,
                )
            finally:
                if staging:
                    shutil.rmtree(staging, ignore_errors=True)
                for directory in output_directories:
                    shutil.rmtree(directory, ignore_errors=True)

        return execute

    for name, (_, spec, path, _) in entries.items():
        app.router.add_post("/catalog/" + name + path, handler(name, spec))
        if name == "birefnet":
            # Preserve the registered legacy profile while clients migrate.
            app.router.add_post("/catalog/birefnet/v1/image-transformations", handler(name, spec))

    async def health(request):
        return web.json_response({"status": "ready", "capabilities": list(entries)})

    app.router.add_get("/healthz", health)

    documents = {
        name: catalog_document(name, spec.document) for name, (_, spec, _, _) in entries.items()
    }

    def app_openapi(name):
        # A free control-plane GET: the published document's exact bytes, never a
        # metered inference call. The same bytes are what the site ships.
        body = document_bytes(documents[name])

        async def describe(request):
            return web.Response(body=body, content_type="application/openapi+json")

        return describe

    for name in documents:
        app.router.add_get(f"/catalog/{name}/openapi.json", app_openapi(name))

    async def openapi(request):
        """Every app in one document, at the paths this process serves them on."""
        combined = {
            "openapi": "3.1.0",
            "info": {"title": "ComfyStream synchronous catalog", "version": VERSION},
            "paths": {
                f"/catalog/{name}{path}": item
                for name, one in documents.items()
                for path, item in one["paths"].items()
            },
        }
        return web.Response(body=document_bytes(combined), content_type="application/openapi+json")

    app.router.add_get("/openapi.json", openapi)
    return app


def create_app(client, config, *, orchestrator, secret, runner_url, register_fn=None):
    app = web.Application(client_max_size=32 * 1024 * 1024)
    mount(
        app,
        client,
        config,
        orchestrator=orchestrator,
        secret=secret,
        runner_url=runner_url,
        register_fn=register_fn,
    )
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int, default=8993)
    args = parser.parse_args()
    state = Path(os.environ.get("COMFYSTREAM_CAPABILITY_STATE", "/state"))
    for folder in ("inputs", "outputs"):
        (state / folder).mkdir(parents=True, exist_ok=True)
    client = build_clients(
        workspace=os.environ["COMFYUI_CWD"],
        input_dir=str(state / "inputs"),
        output_dir=str(state / "outputs"),
        capacity_file=os.environ["COMFYSTREAM_CAPACITY_FILE"],
        gpus=parse_gpus(os.environ["COMFYSTREAM_CATALOG_GPUS"])
        if os.environ.get("COMFYSTREAM_CATALOG_GPUS")
        else [os.environ.get("CUDA_VISIBLE_DEVICES", "0")],
    )
    app = create_app(
        client,
        json.loads(Path(args.config).read_text()),
        orchestrator=os.environ["LIVEPEER_ORCH_URL"],
        secret=os.environ["LIVEPEER_ORCH_SECRET"],
        runner_url=f"http://127.0.0.1:{args.port}",
    )
    web.run_app(
        app,
        host="127.0.0.1",
        port=args.port,
        handler_cancellation=True,
        access_log=None,
        max_field_size=262144,
        max_line_size=262144,
    )


if __name__ == "__main__":
    main()
