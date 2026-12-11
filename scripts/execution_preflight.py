#!/usr/bin/env python3
"""Read-only execution readiness for any bound MT5 account."""
import json
from datetime import datetime, timezone

from forex_ai.config import load_execution_enabled, load_runtime_config
from forex_ai.execution.readiness import broker_trade_permitted, execution_blockers
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import account_matches


def main() -> int:
    cfg = load_runtime_config()
    client = MT5Client(cfg)
    try:
        if not client.connect():
            raise RuntimeError("MT5_CONNECT_FAILED")
        account = client.account_info() or {}
        terminal = client.terminal_info() or {}
    except Exception:
        print(json.dumps({"ready": False, "reasons": ["MT5_ACCOUNT_UNAVAILABLE"]}))
        return 3
    finally:
        client.close()
    reasons = execution_blockers(
        cfg.db_path, execution_enabled=load_execution_enabled(),
        account_identity_bound=account_matches(account), now_utc=datetime.now(timezone.utc),
    )
    if not broker_trade_permitted(account, terminal):
        reasons += ("MT5_TRADING_PERMISSION_BLOCKED",)
    print(json.dumps({"ready": not reasons, "reasons": reasons}))
    return 0 if not reasons else 3


if __name__ == "__main__":
    raise SystemExit(main())
