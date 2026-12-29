import base64
import io
import json
import wave
from pathlib import Path

import aiohttp
import numpy as np
import pytest
from aiohttp.test_utils import TestServer
from stream_pack.catalog import load_catalog

from comfystream.server import speech_encoding
from comfystream.server.catalog_runner import DEFAULT_CAPABILITIES, create_app, declarations


def wav_fixture(samples=1024, rate=24000) -> bytes:
    """A short mono int16 WAV the speech encoder can read."""
    data = (np.sin(np.linspace(0, 20 * np.pi, samples)) * 12000).astype(np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(data.tobytes())
    return buffer.getvalue()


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
        if name == "qwen-customvoice":
            path = directory / "result.wav"
            path.write_bytes(wav_fixture())
            return {"artifacts": [{"path": str(path), "media_type": "audio/wav"}]}
        path = directory / "result.png"
        path.write_bytes(b"image fixture")
        return {"artifacts": [{"path": str(path), "media_type": "image/png"}]}

    async def close(self):
        self.closed = True


def config():
    return {
        "image": "example/runner@sha256:" + "a" * 64,
        "capacity_group": "ada0",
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
        assert len(registrations) == len(DEFAULT_CAPABILITIES)
        assert all(r["mode"] == "single-shot" and r["unit"] == "fixed" for r in registrations)
        metadata = [json.loads(r["metadata"]) for r in registrations]
        assert {m["capacity_group"]["id"] for m in metadata} == {"ada0"}
        assert {m["runner_contract"] for m in metadata} == {1}
        assert all(len(r["metadata"].encode()) <= 1024 for r in registrations)
        names = {m["model"]["name"] for m in metadata}
        assert len(names) == len(DEFAULT_CAPABILITIES)
        assert not any("Qwen" in name and "CustomVoice" not in name for name in names)
        assert {m["runtime"]["image"] for m in metadata} == {"sha256:" + "a" * 64}
        profiles = {
            endpoint["profile"] for item in metadata for endpoint in item["endpoints"].values()
        }
        assert profiles == {
            "openai.images.v1",
            "openai.transcriptions.v1",
            "openai.speech.v1",
            "comfystream.image-transformations.v1",
            "comfystream.music.v1",
            "comfystream.meshes.v1",
        }
        flux = next(
            m for m in metadata if m["model"]["name"] == "black-forest-labs/FLUX.2-klein-4B"
        )
        assert flux["endpoints"] == {
            "images": {
                "profile": "openai.images.v1",
                "path": "/v1/images/generations",
                "method": "POST",
            }
        }
        raw = [r["metadata"] for r in registrations]
        assert all("inference_contract" not in item for item in metadata)
        assert all("stream_usage" not in item for item in raw)
        async with aiohttp.ClientSession() as http:
            async with http.get(server.make_url("/openapi.json")) as response:
                schema = await response.json()
                assert schema["openapi"] == "3.1.0"
                assert len(schema["paths"]) == len(DEFAULT_CAPABILITIES)
                assert all("requestBody" in path["post"] for path in schema["paths"].values())
                transcription = schema["paths"]["/catalog/whisper/v1/audio/transcriptions"]["post"][
                    "requestBody"
                ]["content"]
                assert set(transcription) == {"application/json", "multipart/form-data"}
            async with http.post(server.make_url("/catalog/flux-image")) as response:
                assert response.status == 404
                assert await response.json() == {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "Invalid URL (POST /); use POST /v1/images/generations",
                        "param": None,
                        "code": "unknown_url",
                    }
                }
            async with http.get(
                server.make_url("/catalog/flux-image/v1/images/generations")
            ) as response:
                assert response.status == 405
                assert (
                    "use POST /v1/images/generations" in (await response.json())["error"]["message"]
                )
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
            speech_model = client.catalog["qwen-customvoice"].document["model"]["source"]
            async with http.post(
                server.make_url("/catalog/qwen-customvoice/v1/audio/speech"),
                json={"model": speech_model, "input": "Hello there", "response_format": "wav"},
            ) as response:
                assert response.status == 200
                assert response.headers["Content-Type"].startswith("audio/wav")
                samples, rate = speech_encoding.load(await response.read())
                assert rate == 24000 and samples.size > 0
            assert client.calls[-1][1] == {"input": "Hello there"}
            async with http.post(
                server.make_url("/catalog/qwen-customvoice/v1/audio/speech"),
                json={"model": speech_model, "input": "Hello there"},
            ) as response:
                assert response.status == 200
                assert response.headers["Content-Type"].startswith("audio/mpeg")
                assert await response.read()  # encoded mp3 of the same fixture
            async with http.post(
                server.make_url("/catalog/qwen-customvoice/v1/audio/speech"),
                json={"model": speech_model, "input": "Hello there", "response_format": "midi"},
            ) as response:
                assert response.status == 400
            for payload in (
                {"model": model, "prompt": "cat", "unknown": True},
                {"model": "other", "prompt": "cat"},
            ):
                async with http.post(
                    server.make_url("/catalog/flux-image/v1/images/generations"), json=payload
                ) as response:
                    assert response.status == 400
            async with http.post(
                server.make_url("/catalog/birefnet/v1/images/edits"),
                json={
                    "model": client.catalog["birefnet"].document["model"]["source"],
                    "image": "/etc/passwd",
                },
            ) as response:
                assert response.status == 400
            edit = aiohttp.FormData()
            edit.add_field("model", client.catalog["birefnet"].document["model"]["source"])
            edit.add_field("image", b"png fixture", filename="input.png", content_type="image/png")
            edit.add_field("n", "1")
            async with http.post(
                server.make_url("/catalog/birefnet/v1/images/edits"), data=edit
            ) as response:
                assert response.status == 200
                assert (
                    base64.b64decode((await response.json())["data"][0]["b64_json"])
                    == b"image fixture"
                )
        assert len(client.calls) == 5
        assert list(Path(client.input_dir).iterdir()) == []
        assert list(Path(client.output_dir).iterdir()) == []
    assert len(closed) == len(DEFAULT_CAPABILITIES) and client.closed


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
