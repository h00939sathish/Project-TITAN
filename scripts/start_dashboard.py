"""Start the TITAN dashboard."""

import os
import sys

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(root, "src") not in sys.path:
    sys.path.insert(0, os.path.join(root, "src"))
if root not in sys.path:
    sys.path.insert(0, root)

from dashboard.server import run


def main() -> None:
    run(host="127.0.0.1", port=8082)


if __name__ == "__main__":
    main()
