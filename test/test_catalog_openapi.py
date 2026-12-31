"""Each catalog app's document, against the runner that serves the app."""

import json

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from jsonschema import Draft202012Validator
from openapi_spec_validator import OpenAPIV31SpecValidator, validate
from stream_pack.catalog import load_catalog
from test_catalog_runner import Client, config

from comfystream.openapi.__main__ import documents
from comfystream.openapi.catalog import PATHS, catalog_document, sizes
from comfystream.openapi.common import openapi_link
from comfystream.server.catalog_runner import DEFAULT_CAPABILITIES, create_app, declarations

PUBLISHED = "https://docs.example/openapi-abc/flux-image.openapi.json"


def schema_of(name, media_type="application/json"):
    [item] = documents()[name]["paths"].values()
    return item["post"]["requestBody"]["content"][media_type]["schema"]


@pytest.mark.parametrize("name", ["voice-agent", *DEFAULT_CAPABILITIES])
def test_every_app_has_a_valid_document_with_paths_relative_to_the_app(name):
    document = documents()[name]
    validate(document, cls=OpenAPIV31SpecValidator)
    json.dumps(document)
    assert not any(path.startswith("/catalog") for path in document["paths"])


def test_an_image_request_the_model_would_refuse_can_be_refused_from_its_document():
    capability = load_catalog()["flux-image"]
    takes = Draft202012Validator(schema_of("flux-image"))
    request = {"model": capability.document["model"]["source"], "prompt": "a cat"}
    for size in schema_of("flux-image")["properties"]["size"]["enum"]:
        assert takes.is_valid(request | {"size": size})
        width, height = map(int, size.split("x"))
        capability.validate({"prompt": "a cat", "width": width, "height": height})
    assert takes.is_valid(request | {"width": 840, "height": 512, "n": 1})
    for refused in ({"size": "2048x2048"}, {"size": "128x128"}, {"n": 2}, {"quality": "hd"}):
        assert not takes.is_valid(request | refused)


def test_sizes_follow_the_models_limits():
    side = {"minimum": 512, "maximum": 800}
    assert sizes({"width": side, "height": side | {"maximum": 512}}) == ["512x512", "768x512"]


def test_a_transcription_takes_a_file_in_a_form_or_inline():
    form = schema_of("whisper", "multipart/form-data")
    inline = schema_of("whisper")
    for schema in (form, inline):
        assert set(schema["properties"]) == {"file", "language", "model", "response_format"}
        assert set(schema["required"]) == {"file", "model"}
    assert form["properties"]["file"]["format"] == "binary"
    assert "pattern" in inline["properties"]["file"]


@pytest.mark.asyncio
async def test_the_runner_serves_and_advertises_each_apps_document(tmp_path):
    client, registrations = Client(tmp_path), {}
    deployment = config()
    deployment["models"]["flux-image"]["openapi_url"] = PUBLISHED

    async def register(orchestrator, **kwargs):
        registrations[kwargs["runner_url"].rsplit("/", 1)[1]] = kwargs

        class Registration:
            async def close(self):
                pass

        return Registration()

    app = create_app(
        client,
        deployment,
        orchestrator="https://orch",
        secret="secret",
        runner_url="http://127.0.0.1:8993",
        register_fn=register,
    )
    async with TestServer(app) as server, aiohttp.ClientSession() as http:
        for name in DEFAULT_CAPABILITIES:
            async with http.get(server.make_url(f"/catalog/{name}/openapi.json")) as response:
                # The control-plane route serves the published document's exact bytes.
                document = json.loads((await response.read()).decode())
            assert document == catalog_document(name, client.catalog[name].document)
            # A caller's path under the app reaches this route through the orchestrator.
            [path] = document["paths"]
            assert path == PATHS[client.catalog[name].document["operation"]]
            async with http.post(server.make_url(f"/catalog/{name}{path}"), json={}) as response:
                assert response.status == 400
    assert registrations["flux-image"]["openapi_url"] == PUBLISHED
    assert all("openapi_url" not in kw for n, kw in registrations.items() if n != "flux-image")


@pytest.mark.parametrize("url", ["http://docs.example/a.json", "/openapi.json", "https://u:p@h/a"])
def test_an_address_callers_cannot_use_is_refused_before_anything_is_advertised(tmp_path, url):
    deployment = config()
    deployment["models"]["whisper"]["openapi_url"] = url
    with pytest.raises(ValueError):
        declarations(Client(tmp_path), deployment)
    with pytest.raises(ValueError):
        openapi_link(url)
    assert openapi_link("") == {}


def test_edit_advertises_multipart_image_and_fixed_model():
    assert PATHS["image_transformations"] == "/v1/images/edits"
    schema = schema_of("birefnet", "multipart/form-data")
    assert schema["properties"]["image"]["format"] == "binary"
    assert {"image", "model"} <= set(schema["required"])
