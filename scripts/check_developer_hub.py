import hashlib
from pathlib import Path
from urllib.parse import urlparse
import json, yaml, zipfile
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
site = root / "website"
manifest = json.loads((site / "schemas" / "manifest.json").read_text(encoding="utf8"))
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
    # Forward-looking: when kind: capability entries appear in the index (Phase
    # 2), they must be represented on the site. Today only kind: realtime
    # entries exist, so this passes trivially.
    capabilities = [p for p in index["pipelines"] if p.get("kind") == "capability"]
    for card in page.locator("#cards article").all():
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
                assert archive.read(portable["snapshot"]) == (path.parent / "snapshot.yaml").read_bytes()
        assert json.loads(workflow.read_bytes())
    assert not expected
    # Every kind: capability entry must be represented on the site: named in
    # the page text and linked to its manifest under pipelines/. Passes
    # trivially while the index holds only kind: realtime entries.
    text = page.inner_text("body")
    for entry in capabilities:
        assert entry["id"] in text, "capability entry missing from the site: " + entry["id"]
        assert entry["path"].removeprefix("pipelines/") in page.content(), \
            "capability manifest not linked from the site: " + entry["path"]
    page.select_option("#memory", "8192")
    assert page.locator("#cards article").count() == 2
    for name, result in [("FLUX","Cold"),("SD Turbo","Busy"),("End session","Session"),
                         ("FLUX","Warm"),("End session","Session"),("SD Turbo","Evict")]:
        page.get_by_role("button",name=name).click()
        assert page.inner_text("#state").startswith(result)
    for schema in (site / "schemas").glob("*.openapi.json"):
        page.select_option("#app",schema.name.split(".")[0])
        assert page.get_attribute("#schema","href") == "schemas/" + schema.name
        paths = json.loads(schema.read_bytes())["paths"]
        assert page.inner_text("#paths").splitlines() == [
            method.upper()+" "+path for path, ops in paths.items()
            for method in ops if method in {"get","post","delete","patch","put"}]
        # Every shipped document is served by its runner at the manifest's control
        # path, on the runner's own domain, with exactly these bytes.
        data = schema.read_bytes()
        model, info = by_digest[hashlib.sha256(data).hexdigest()]
        assert info["openapi_path"].startswith("/") and " " not in info["openapi_path"]
        assert "Served by the runner at " + info["openapi_path"] in page.inner_text("#served")
    assert len(by_digest) == len(list((site / "schemas").glob("*.openapi.json")))
    # ── Showcase demo assertions (both widths) ─────────────────────────────
    # Each new demo container must exist, be non-empty, and carry the minimum
    # structure the spec asks for. The VRAM-vs-index, bundle, digest/served
    # and route-inspection assertions above are unchanged.
    for width in (390, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        # Hub-spoke SVG: present, with 7+ spoke nodes and a hub.
        assert page.locator("#hub-svg").count() == 1, "hub-spoke SVG missing"
        assert page.locator("#hub-svg .spoke-node").count() >= 7, "fewer than 7 spokes"
        assert page.locator("#hub-svg .hub-core").count() == 1, "hub node missing"
        # Capabilities grid: at least one card, each with a VRAM meter, and
        # every card's VRAM figure must match pipelines/index.yaml (the grid
        # embeds the index; this keeps the two from drifting).
        assert page.locator("#cap-cards article").count() >= 1, "capabilities grid empty"
        assert page.locator("#cap-cards .meter").count() >= 1, "capability VRAM meter missing"
        index_vram = {p["id"]: p["requirements"]["min_vram_mb"] for p in index["pipelines"]}
        for card in page.locator("#cap-cards article").all():
            cap_id = card.locator(".cap-id").inner_text()
            assert cap_id in index_vram, "capability card has no index entry: " + cap_id
            assert f"{index_vram[cap_id]} MB" in card.inner_text(), \
                "capability card VRAM does not match the index: " + cap_id
        # GPU reuse timeline: at least 3 residency blocks and a rule panel.
        assert page.locator("#tl-blocks .tl-block").count() >= 3, "timeline has fewer than 3 blocks"
        assert page.locator("#tl-rule").count() == 1, "timeline rule panel missing"
        # OpenAI mapping: arrows section non-empty (request → runner pairs).
        assert page.locator("#openai-map .map-arrow").count() >= 1, "mapping arrows missing"
        assert page.locator("#openai-map .map-runner").count() >= 1, "mapping runners missing"
        # Cold-vs-warm hero timeline present and wired to the state line.
        assert page.locator("#cw-timeline").count() == 1, "cold/warm timeline missing"
        # API control-path rows: one per shipped schema document.
        assert page.locator("#ctl-paths .ctl-row").count() == len(list((site / "schemas").glob("*.openapi.json"))), \
            "control-path rows do not match shipped schemas"
    # The state cycle still drives the cold/warm timeline (data-state mirror).
    # End any open session first so the next start() takes the cold/evict path.
    page.get_by_role("button", name="End session").click()
    page.get_by_role("button", name="FLUX", exact=True).click()
    assert page.inner_text("#state").startswith(("Cold", "Evict"))
    assert page.evaluate("document.getElementById('cw-bar').style.width") != "", "cold/warm bar not driven by state"
    assert not errors, errors
    browser.close()
print("Developer hub checks passed")
