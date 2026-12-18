#!/usr/bin/env python3
"""Next-version manual-position watchdog; no service is installed by this script.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 16:40
"""
from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

ROOT_SRC = Path(__file__).resolve().parent.parent / "src"
if ROOT_SRC.is_dir() and str(ROOT_SRC) not in sys.path:
    sys.path.insert(0, str(ROOT_SRC))


def main(*, client_factory: Callable | None = None, stop: Callable[[], bool] | None = None,
         sleep: Callable[[float], None] | None = None) -> int:
    """Connect only when explicitly invoked; never start via import."""
    import time
    from forex_ai.config import load_runtime_config
    from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
    from forex_ai.execution.manual_protection_manager import protect_positions
    from forex_ai.execution.manual_runner import run_watchdog
    from forex_ai.execution.manual_watchdog_sweep import load_owned_position_identity
    from forex_ai.journal.worker_boot import initialize
    from forex_ai.kernel.health import BackoffPolicy
    from forex_ai.mt5.client import MT5Client

    cfg = load_runtime_config()
    stop_fn = stop or (lambda: False)
    sleep_fn = sleep or time.sleep
    backoff = BackoffPolicy(base_seconds=0.5, max_seconds=30.0)
    client = (client_factory or MT5Client)(cfg)
    try:
        initialize(cfg.db_path)
        attempt = 0
        while not client.connect():
            client.close()
            if stop_fn():
                return 4
            sleep_fn(backoff.delay(attempt))
            attempt += 1
        adapter = ManualMT5Adapter(client)
        adapter.bulk_client_factory = lambda: (client_factory or MT5Client)(cfg)
        owned_cb = lambda: load_owned_position_identity(
            cfg.db_path, account_fingerprint=(adapter.journal_fingerprint(), adapter.fingerprint()),
        )
        protected_cb = lambda rows, fp: protect_positions(
            db_path=cfg.db_path,
            broker=adapter,
            rows=rows,
            account_fingerprint=fp,
            owned=owned_cb,
        )
        run_watchdog(
            db_path=cfg.db_path,
            broker=adapter,
            owned=owned_cb,
            stop=stop_fn,
            protected=protected_cb,
            bulk=True,
        )
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
