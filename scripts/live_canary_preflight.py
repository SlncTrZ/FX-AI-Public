#!/usr/bin/env python3
"""Compatibility entrypoint for the shared MT5 execution preflight."""
if __package__:
    from .execution_preflight import main
else:
    from execution_preflight import main


if __name__ == "__main__":
    raise SystemExit(main())
