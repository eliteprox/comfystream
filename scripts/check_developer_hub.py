import hashlib
import json
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import yaml
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
site = root / "website"
manifest = json.loads((site / "schemas" / "manifest.json").read_text(encoding="utf8"))
# The in-band shape signal: 2 is app + openapi_path + sha256 (see the migration
# note in docs/handoffs/same-domain-schemas.md); a manifest without it, or with
# any other version, is the retired revision + openapi_url shape.
assert manifest.get("manifest_version") == 2, "manifest.json is not manifest_version 2"
by_digest = {info["sha256"]: (model, info) for model, info in manifest["models"].items()}
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel="chrome")
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto((site / "index.html").as_uri())
    for width in (390, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    index = yaml.safe_load((root / "pipelines/index.yaml").read_text(encoding="utf8"))
    expected = {p["path"]: p["requirements"]["min_vram_mb"] for p in index["pipelines"]}
    for card in page.locator("article").all():
        bundle, graph, manifest = [a.get_attribute("href") for a in card.locator("a").all()]
        path = root / urlparse(manifest).path.split("/", 5)[5]
        mb = expected.pop(path.parent.relative_to(root).as_posix())
        assert f"{mb} MB" in card.inner_text()
        workflow = path.parent / yaml.safe_load(path.read_text(encoding="utf8"))["workflow"]
        assert graph.endswith("/" + workflow.resolve().relative_to(root).as_posix())
        with zipfile.ZipFile(site / bundle) as archive:
            portable = yaml.safe_load(archive.read("pipeline.yaml"))
            assert archive.read(portable["workflow"]) == workflow.read_bytes()
            if "snapshot" in portable:
                assert (
                    archive.read(portable["snapshot"])
                    == (path.parent / "snapshot.yaml").read_bytes()
                )
        assert json.loads(workflow.read_bytes())
    assert not expected
    page.select_option("#memory", "8192")
    assert page.locator("article").count() == 2
    for name, result in [
        ("FLUX", "Cold"),
        ("SD Turbo", "Busy"),
        ("End session", "Session"),
        ("FLUX", "Warm"),
        ("End session", "Session"),
        ("SD Turbo", "Evict"),
    ]:
        page.get_by_role("button", name=name).click()
        assert page.inner_text("#state").startswith(result)
    for schema in (site / "schemas").glob("*.openapi.json"):
        page.select_option("#app", schema.name.split(".")[0])
        assert page.get_attribute("#schema", "href") == "schemas/" + schema.name
        paths = json.loads(schema.read_bytes())["paths"]
        assert page.inner_text("#paths").splitlines() == [
            method.upper() + " " + path
            for path, ops in paths.items()
            for method in ops
            if method in {"get", "post", "delete", "patch", "put"}
        ]
        # Every shipped document is served by its runner at the manifest's control
        # path, on the runner's own domain, with exactly these bytes.
        data = schema.read_bytes()
        model, info = by_digest[hashlib.sha256(data).hexdigest()]
        assert info["openapi_path"].startswith("/") and " " not in info["openapi_path"]
        assert "Served by the runner at " + info["openapi_path"] in page.inner_text("#served")
    assert len(by_digest) == len(list((site / "schemas").glob("*.openapi.json")))
    assert not errors, errors
    browser.close()
print("Developer hub checks passed")
