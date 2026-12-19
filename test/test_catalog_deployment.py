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


@pytest.mark.parametrize(
    "path", sorted((ROOT / "deploy/catalog").glob("*.json")), ids=lambda path: path.stem
)
def test_a_hosts_settings_make_a_deployment_the_runner_accepts(tmp_path, path):
    deployment = renderer.render(json.loads(path.read_text()), RECORD)
    assert set(declarations(Client(tmp_path), deployment)) == set(DEFAULT_CAPABILITIES)
    for name, model in deployment["models"].items():
        folder, file = model["openapi_url"].rsplit("/", 1)
        assert folder == renderer.DOCUMENTS + "/" + RECORD["source_revision"]
        assert file.removesuffix(".openapi.json") in documents()


def test_another_runners_build_record_is_refused():
    with pytest.raises(ValueError, match="voice"):
        renderer.render({"capacity_group": "g", "models": {}}, RECORD | {"role": "voice"})
