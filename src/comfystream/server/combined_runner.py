"""Combined runner entrypoint: the live surface plus the catalog on one port.

The combined role serves realtime pipelines and catalog capabilities from a
single process, so one container can scale capacity across every GPU it sees.
It is the live runner with a catalog deployment mounted beside it.
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    if not os.environ.get("COMFYSTREAM_CATALOG_CONFIG") and "--catalog-config" not in sys.argv:
        raise SystemExit(
            "The combined runner requires a catalog deployment: set "
            "COMFYSTREAM_CATALOG_CONFIG or pass --catalog-config."
        )
    from comfystream.server.live_runner import main as live_main

    live_main()


if __name__ == "__main__":
    main()