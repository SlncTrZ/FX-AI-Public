#!/usr/bin/env python3
"""Archive bounded no-setup scan history without discarding evidence."""
from pathlib import Path
import json
import os
from forex_ai.config import load_runtime_config
from forex_ai.runtime.scan_archive import archive_scan_records, load_archive_settings


def main():
    cfg = load_runtime_config()
    destination = Path(os.environ.get("FOREX_AI_SCAN_ARCHIVE_DIR",
                                     cfg.db_path.parent / "scan-archive")).expanduser()
    result = archive_scan_records(cfg.db_path, destination, settings=load_archive_settings())
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
