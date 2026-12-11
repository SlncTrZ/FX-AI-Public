"""Retired CLI: unified Plug-and-Play packages no longer use certificate JSON."""
from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    print(
        "CERTIFICATES_RETIRED: unified Plug-and-Play packages use "
        "deploy/strategy-package-pins.json + Owner UI mode control.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
