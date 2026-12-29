"""Module execution entry point: ``python -m gimp_mcp_fast``."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
