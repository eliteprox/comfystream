"""Combined runner entrypoint: the live surface plus the catalog on one port.

The combined role serves realtime pipelines and catalog capabilities from a
single process, so one container can scale capacity across every GPU it sees.
It is the live runner with a catalog deployment mounted beside it.
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    # argparse accepts both "--catalog-config PATH" and "--catalog-config=PATH",
    # so the guard must match either form, not just the bare flag.
    has_catalog_arg = any(
        arg == "--catalog-config" or arg.startswith("--catalog-config=")
        for arg in sys.argv[1:]
    )
    if not os.environ.get("COMFYSTREAM_CATALOG_CONFIG") and not has_catalog_arg:
        raise SystemExit(
            "The combined runner requires a catalog deployment: set "
            "COMFYSTREAM_CATALOG_CONFIG or pass --catalog-config."
        )
    from comfystream.server.live_runner import main as live_main

    live_main()


if __name__ == "__main__":
    main()