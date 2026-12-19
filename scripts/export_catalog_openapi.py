"""Write each catalog capability's public OpenAPI document as <capability>.json.

Host the output directory at the deployment's openapi_base_url so the
openapi_url each registration advertises resolves to these files.
"""

import argparse
import json
from pathlib import Path

from stream_pack.catalog import load_catalog

from comfystream.server.catalog_runner import DEFAULT_CAPABILITIES, capability_openapi


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    catalog = load_catalog()
    args.output.mkdir(parents=True, exist_ok=True)
    for name in DEFAULT_CAPABILITIES:
        document = capability_openapi(name, catalog[name])
        destination = args.output / f"{name}.json"
        destination.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    print(f"Wrote {len(DEFAULT_CAPABILITIES)} capability documents to {args.output}")


if __name__ == "__main__":
    main()
