#!/usr/bin/env python3
"""Refresh the local agent-facing OHLC snapshot once, without broker mutations."""
from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from forex_ai.config import load_runtime_config  # noqa: E402
from forex_ai.mt5.client import MT5Client  # noqa: E402
from forex_ai.runtime.candle_export import (  # noqa: E402
    candle_export_path,
    capture_candles,
    publish_candles,
    unavailable_snapshot,
)

logger = logging.getLogger(__name__)


def main() -> int:
    config = load_runtime_config()
    target = candle_export_path(config.db_path.parent)
    client = None
    now = datetime.now(UTC)
    try:
        client = MT5Client(config)
        snapshot = (capture_candles(client, config.symbols, now=datetime.now(UTC)) if client.connect()
                    else unavailable_snapshot("MT5_CONNECT_FAILED", now))
    except Exception as exc:
        logger.warning("Candle capture failed: %s", type(exc).__name__)
        snapshot = unavailable_snapshot("MT5_CAPTURE_FAILED", now)
    finally:
        try:
            if client is not None:
                client.close()
        except Exception as exc:
            logger.warning("Candle connection close failed: %s", type(exc).__name__)
    publish_candles(target, snapshot)
    print(f"CANDLE_EXPORT {snapshot['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
