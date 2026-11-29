"""Deprecated Stitch HTML binding script (disabled under ADR-041).

Stitch fixture injection into dashboard HTML entrypoints is permanently disabled.
"""

from __future__ import annotations

import sys

DEPRECATION_NOTICE = (
    "scripts/inject_live_bindings.py is disabled under ADR-041: "
    "stitch fixture injection is deprecated and removed. "
    "Use the curated read-only dashboard assets in dashboard/ instead."
)


def main() -> None:
    """Refuse execution because stitch fixture injection is disabled."""
    print(DEPRECATION_NOTICE, file=sys.stderr)
    raise RuntimeError(DEPRECATION_NOTICE)


if __name__ == "__main__":
    main()
