import base64
import json
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from stream_pack.catalog import load_catalog

from comfystream.server.catalog_runner import (
    DEFAULT_CAPABILITIES,
    capability_openapi,
    create_app,
    declarations,
)


class Client:
    def __init__(self, tmp_path):
        self.catalog = load_catalog()
        self.input_dir = str(tmp_path / "inputs")
        self.output_dir = str(tmp_path / "outputs")
        Path(self.input_dir).mkdir()
        Path(self.output_dir).mkdir()
        self.calls = []
        self.validated = []
        self.closed = False

    async def validate_capabilities(self, names):
        self.validated = names

    async def execute(self, name, inputs, *, timeout):
        self.calls.append((name, inputs))
        if name == "whisper":
            assert (Path(self.input_dir) / inputs["audio"]).read_bytes() == b"wav fixture"
            return {"text": "transcribed", "artifacts": []}
        directory = Path(self.output_dir) / "request_fixture"
        directory.mkdir()
        path = directory / "result.png"
        path.write_bytes(b"image fixture")
        return {"artifacts": [{"path": str(path), "media_type": "image/png"}]}

    async def close(self):
        self.closed = True


def config():
    return {
        "image": "example/runner@sha256:" + "a" * 64,
        "capacity_group": "ada0",
        "openapi_base_url": "https://openapi.edge.eliteencoder.net/runners/comfystream",
        "models": {
            name: {"app": "catalog-" + name, "runner_id": "ada-" + name, "price": "0.01"}
            for name in DEFAULT_CAPABILITIES
        },
    }


@pytest.mark.asyncio
async def test_exact_model_registrations_dispatch_sdk_shapes_and_cleanup(tmp_path):
    client = Client(tmp_path)
    registrations, closed = [], []

    async def register(orchestrator, **kwargs):
        import inspect

        from livepeer_gateway.live_runner import register_runner

        inspect.signature(register_runner).bind(orchestrator, **kwargs)
        assert client.validated == list(DEFAULT_CAPABILITIES)
        registrations.append(kwargs)

        class Registration:
            async def close(self):
                closed.append(kwargs["runner_id"])

        return Registration()

    app = create_app(
        client,
        config(),
        orchestrator="https://orch",
        secret="secret",
        runner_url="http://127.0.0.1:8993",
        register_fn=register,
    )
    async with TestServer(app) as server:
        assert len(registrations) == 5
        assert all(r["mode"] == "single-shot" and r["unit"] == "fixed" for r in registrations)
        metadata = [json.loads(r["metadata"]) for r in registrations]
        assert {m["capacity_group"]["id"] for m in metadata} == {"ada0"}
        assert {m["runner_contract"] for m in metadata} == {1}
        assert all(len(r["metadata"].encode()) <= 1024 for r in registrations)
        names = {m["model"]["name"] for m in metadata}
        assert len(names) == 5
        assert not any("Qwen" in name or "Wan" in name for name in names)
        assert {m["runtime"]["image"] for m in metadata} == {"sha256:" + "a" * 64}
        profiles = {
            endpoint["profile"]
            for item in metadata
            for endpoint in item["endpoints"].values()
        }
        assert profiles == {
            "openai.images.v1",
            "openai.transcriptions.v1",
            "comfystream.image-transformations.v1",
            "comfystream.music.v1",
            "comfystream.meshes.v1",
        }
        flux = next(m for m in metadata if m["model"]["name"] == "black-forest-labs/FLUX.2-klein-4B")
        assert flux["endpoints"] == {
            "images": {
                "profile": "openai.images.v1",
                "path": "/v1/images/generations",
                "method": "POST",
                "openapi_url": "https://openapi.edge.eliteencoder.net/runners/comfystream/flux-image.json",
            }
        }
        raw = [r["metadata"] for r in registrations]
        assert all("inference_contract" not in item for item in metadata)
        assert all("stream_usage" not in item for item in raw)
        async with aiohttp.ClientSession() as http:
            async with http.get(server.make_url("/openapi.json")) as response:
                schema = await response.json()
                assert schema["openapi"] == "3.1.0" and len(schema["paths"]) == 5
                assert all("requestBody" in path["post"] for path in schema["paths"].values())
                transcription = schema["paths"]["/catalog/whisper/v1/audio/transcriptions"]["post"][
                    "requestBody"
                ]["content"]
                assert set(transcription) == {"application/json", "multipart/form-data"}
            async with http.post(server.make_url("/catalog/flux-image"), json={}) as response:
                assert response.status == 404
                assert (await response.json())["error"] == {
                    "type": "invalid_request_error",
                    "message": "Invalid URL (POST /); use POST /v1/images/generations",
                    "param": None,
                    "code": "unknown_url",
                }
            async with http.get(
                server.make_url("/catalog/flux-image/v1/images/generations")
            ) as response:
                assert response.status == 405
                assert "use POST /v1/images/generations" in (await response.json())["error"]["message"]
            model = client.catalog["flux-image"].document["model"]["source"]
            async with http.post(
                server.make_url("/catalog/flux-image/v1/images/generations"),
                json={"model": model, "prompt": "cat", "size": "256x256"},
            ) as response:
                assert response.status == 200
                assert (await response.json())["data"] == [
                    {"b64_json": base64.b64encode(b"image fixture").decode()}
                ]
            assert client.calls[0][1] == {"prompt": "cat", "width": 256, "height": 256}
            form = aiohttp.FormData()
            form.add_field("model", client.catalog["whisper"].document["model"]["source"])
            form.add_field(
                "file", b"wav fixture", filename="../../input.wav", content_type="audio/wav"
            )
            async with http.post(
                server.make_url("/catalog/whisper/v1/audio/transcriptions"), data=form
            ) as response:
                assert response.status == 200 and await response.json() == {"text": "transcribed"}
            for payload in (
                {"model": model, "prompt": "cat", "unknown": True},
                {"model": "other", "prompt": "cat"},
            ):
                async with http.post(
                    server.make_url("/catalog/flux-image/v1/images/generations"), json=payload
                ) as response:
                    assert response.status == 400
            async with http.post(
                server.make_url("/catalog/birefnet/v1/image-transformations"),
                json={
                    "model": client.catalog["birefnet"].document["model"]["source"],
                    "image": "/etc/passwd",
                },
            ) as response:
                assert response.status == 400
        assert len(client.calls) == 2
        assert list(Path(client.input_dir).iterdir()) == []
        assert list(Path(client.output_dir).iterdir()) == []
    assert len(closed) == 5 and client.closed


@pytest.mark.asyncio
async def test_partial_registration_failure_unregisters_and_closes_client(tmp_path):
    client = Client(tmp_path)
    closed = []
    calls = []

    async def register(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise RuntimeError("registration failed")

        class Registration:
            async def close(self):
                closed.append(True)

        return Registration()

    app = create_app(
        client,
        config(),
        orchestrator="https://orch",
        secret="secret",
        runner_url="http://127.0.0.1:8993",
        register_fn=register,
    )
    with pytest.raises(RuntimeError):
        async with TestServer(app):
            pass
    assert closed == [True] and client.closed


@pytest.mark.asyncio
async def test_model_failure_is_not_reported_as_a_bad_request(tmp_path, caplog):
    client = Client(tmp_path)

    async def execute(name, inputs, *, timeout):
        raise ValueError("cannot draw " + inputs["prompt"])

    client.execute = execute

    async def register(*args, **kwargs):
        class Registration:
            async def close(self):
                pass

        return Registration()

    app = create_app(
        client,
        config(),
        orchestrator="https://orch",
        secret="secret",
        runner_url="http://127.0.0.1:8993",
        register_fn=register,
    )
    async with TestServer(app) as server, aiohttp.ClientSession() as http:
        async with http.post(
            server.make_url("/catalog/flux-image/v1/images/generations"),
            json={
                "model": client.catalog["flux-image"].document["model"]["source"],
                "prompt": "a private squirrel",
            },
        ) as response:
            assert response.status == 502
            assert (await response.json())["error"]["type"] == "api_error"
    assert "flux-image failed: ValueError at " + __file__ in caplog.text
    assert "squirrel" not in caplog.text


def test_deployment_rejects_omitted_models_and_mutable_images(tmp_path):
    client = Client(tmp_path)
    value = config()
    value["models"]["qwen-chat"] = {"app": "chat", "runner_id": "chat", "price": "1"}
    with pytest.raises(ValueError):
        declarations(client, value)
    value = config()
    value["image"] = "example:latest"
    with pytest.raises(ValueError):
        declarations(client, value)


def test_capability_documents_use_openai_paths_and_the_exact_model(tmp_path):
    client = Client(tmp_path)
    document = capability_openapi("flux-image", client.catalog["flux-image"])
    assert list(document["paths"]) == ["/v1/images/generations"]
    schema = document["paths"]["/v1/images/generations"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert schema["properties"]["model"] == {
        "type": "string",
        "const": "black-forest-labs/FLUX.2-klein-4B",
    }
    assert {"model", "prompt"} <= set(schema["required"])
    assert "width" not in schema["properties"] and "size" in schema["properties"]
    value = config()
    value["openapi_base_url"] = "https://docs.example/"
    with pytest.raises(ValueError, match="openapi_base_url"):
        declarations(client, value)
