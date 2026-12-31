"""Write a catalog runner's deployment file from its host's settings and its image's build record.

The image comes from the build record, so every app runs the commit the record names. The
OpenAPI document of each app is served by the runner itself, on its own domain, at its
control-plane route (``--public-url`` + the route below); no separate host publishes
documents. See docs/deploy-catalog.md.

Single source of truth: the ``openapi_url`` this renderer writes is what the runner
registers in discovery, and discovery's ``openapi_url`` is the authoritative address of
the document. Clients read the fetch location from that field; they never reconstruct it.
The https/hostname/credentials check below is a basic sanity check on ``--public-url`` so
a mistyped origin cannot become the registered address; it is not, and need not be, a
validator of URL shape beyond that, because the registered URL is the only one clients
ever use.
"""

import argparse
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

# The control-plane route each app's document is served at, on the runner's own domain.
DOCUMENT_ROUTE = "/catalog/{app}/openapi.json"


def render(settings, record, public_url):
    if record["role"] != "catalog":
        raise ValueError(f"This is the build record of a {record['role']} image, not a catalog one")
    parts = urlsplit(public_url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise ValueError("The runner's public URL must be a public https URL")
    base = public_url.rstrip("/")
    return {
        "image": "local/comfystream-catalog@" + record["image_id"],
        "capacity_group": settings["capacity_group"],
        "models": {
            name: {**model, "openapi_url": f"{base}{DOCUMENT_ROUTE.format(app=name)}"}
            for name, model in settings["models"].items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument(
        "--public-url", required=True, help="This runner's public https URL, no trailing slash"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    deployment = render(
        json.loads(args.settings.read_text()), json.loads(args.record.read_text()), args.public_url
    )
    # A running container may have the old file mounted, so never write over one.
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(deployment, indent=2) + "\n")


if __name__ == "__main__":
    main()
