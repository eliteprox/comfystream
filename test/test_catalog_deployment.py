"""The committed catalog settings, rendered as a deployment, against the runner that reads it."""

import importlib.util
import json
from pathlib import Path

import pytest
from test_catalog_runner import Client

from comfystream.openapi.__main__ import documents
from comfystream.server.catalog_runner import DEFAULT_CAPABILITIES, declarations

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "catalog_renderer", ROOT / "scripts/render_catalog_deployment.py"
)
renderer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(renderer)

RECORD = {"role": "catalog", "source_revision": "c" * 40, "image_id": "sha256:" + "a" * 64}
PUBLIC_URL = "https://runner.example"


@pytest.mark.parametrize(
    "path", [ROOT / "deploy/examples/catalog.json"], ids=lambda path: path.stem
)
def test_a_hosts_settings_make_a_deployment_the_runner_accepts(tmp_path, path):
    deployment = renderer.render(json.loads(path.read_text()), RECORD, PUBLIC_URL)
    assert set(declarations(Client(tmp_path), deployment)) == set(DEFAULT_CAPABILITIES)
    for name, model in deployment["models"].items():
        # Each app's document is served by the runner itself, on its own domain.
        assert model["openapi_url"] == f"{PUBLIC_URL}/catalog/{name}/openapi.json"
        assert name in documents()


def test_another_runners_build_record_is_refused():
    with pytest.raises(ValueError, match="voice"):
        renderer.render(
            {"capacity_group": "g", "models": {}}, RECORD | {"role": "voice"}, PUBLIC_URL
        )


@pytest.mark.parametrize(
    "url", ["http://runner.example", "https://user:pass@runner.example", "not-a-url"]
)
def test_a_public_url_callers_cannot_use_is_refused(url):
    # A basic sanity check on --public-url only: public https, no embedded
    # credentials. It is not a validator of URL shape: the openapi_url the
    # renderer writes is what the runner registers in discovery, and discovery's
    # openapi_url is the authoritative address clients read, never a URL a
    # client reconstructs.
    with pytest.raises(ValueError, match="public https"):
        renderer.render({"capacity_group": "g", "models": {}}, RECORD, url)


def test_a_proxied_origin_is_registered_as_is():
    # The sanity check deliberately does not reject an origin with a path: an
    # operator behind a proxy registers https://<host>/<prefix>, the renderer
    # appends the control route once, and clients fetch exactly the registered
    # URL discovery reports.
    deployment = renderer.render(
        {"capacity_group": "g", "models": {"flux-image": {}}},
        RECORD,
        "https://orch.example/proxied",
    )
    assert (
        deployment["models"]["flux-image"]["openapi_url"]
        == "https://orch.example/proxied/catalog/flux-image/openapi.json"
    )
