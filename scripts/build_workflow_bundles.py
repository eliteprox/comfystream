"""Package portable API graphs without changing the repository manifests."""
import json
import re
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def build():
    target = ROOT / "website/downloads"
    target.mkdir(exist_ok=True)
    index = yaml.safe_load((ROOT / "pipelines/index.yaml").read_bytes())
    for entry in index["pipelines"]:
        folder = (ROOT / entry["path"]).resolve()
        folder.relative_to(ROOT / "pipelines")
        text = (folder / "pipeline.yaml").read_text(encoding="utf8")
        spec = yaml.safe_load(text)
        graph = (folder / spec["workflow"]).resolve()
        graph.relative_to(ROOT)
        if entry["id"] != spec["id"] or not json.loads(graph.read_bytes()):
            raise ValueError(entry["id"])
        text = re.sub(r"^workflow: .+$", "workflow: workflow-api.json", text, flags=re.M)
        files = {"pipeline.yaml": text.encode(), "workflow-api.json": graph.read_bytes()}
        if "snapshot" in spec:
            if spec["snapshot"] != "snapshot.yaml":
                raise ValueError("Unknown snapshot path")
            files["snapshot.yaml"] = (folder / "snapshot.yaml").read_bytes()
        with zipfile.ZipFile(target / (folder.name + ".zip"), "w") as archive:
            for name, blob in files.items():
                archive.writestr(zipfile.ZipInfo(name), blob, compress_type=zipfile.ZIP_DEFLATED)


if __name__ == "__main__":
    build()
