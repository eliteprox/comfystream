"""Write a catalog runner's deployment file from its host's settings and its image's build record.

The image and the OpenAPI links both come from the record, so every app advertises the documents
of the commit it runs. Publish them first: docs/deploy-catalog.md.
"""

import argparse
import json
import os
from pathlib import Path

# Each commit's documents sit in a folder of their own there, never changed once published.
DOCUMENTS = "https://openapi.edge.eliteencoder.net/runners/comfystream"


def render(settings, record):
    if record["role"] != "catalog":
        raise ValueError(f"This is the build record of a {record['role']} image, not a catalog one")
    documents = f"{DOCUMENTS}/{record['source_revision']}"
    return {
        "image": "local/comfystream-catalog@" + record["image_id"],
        "capacity_group": settings["capacity_group"],
        "models": {
            name: {**model, "openapi_url": f"{documents}/{name}.openapi.json"}
            for name, model in settings["models"].items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    deployment = render(json.loads(args.settings.read_text()), json.loads(args.record.read_text()))
    # A running container may have the old file mounted, so never write over one.
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(deployment, indent=2) + "\n")


if __name__ == "__main__":
    main()
