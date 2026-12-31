"""Write the digest manifest the site ships, from the exact document bytes.

The runner control paths serve the documents; this records which model each
document belongs to, the control-plane path its runner serves it at on the
runner's own domain, and the sha256 of the exact bytes. The bytes come from
``website/schemas/``, which ``scripts/write_schemas.py`` regenerates from the
runner code, so the manifest can never drift from what the runners serve.

    python scripts/release_manifest.py [FOLDER]
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from write_schemas import manifest  # noqa: E402

if __name__ == "__main__":
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "website" / "schemas"
    (folder / "manifest.json").write_text(
        json.dumps(manifest(folder), indent=2, sort_keys=True) + "\n", encoding="utf8"
    )
