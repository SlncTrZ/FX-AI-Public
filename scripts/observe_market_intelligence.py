#!/usr/bin/env python3
"""Bounded independent BTC/XAU observation; no scanner/executor invocation."""
from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime, timezone

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable
from forex_ai.config import load_runtime_config
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.worker_boot import initialize
from forex_ai.market.intelligence import observe_symbol, observe_unavailable
from forex_ai.market.signal_matrix import build_matrix, observe_matrix
from forex_ai.market.shadow_scoring import score_matrix, observe_score
from forex_ai.strategy.config import load_strategy_snapshot
from forex_ai.mt5.account_symbols import resolve_account_symbol
from forex_ai.mt5.client import MT5Client
from forex_ai.mt5.symbols import resolve_symbol_strict

UTC = timezone.utc
DEFAULT_MONITORS = ("XAUUSD", "BTCUSD")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--existing-db", action="store_true", help="Use existing journal without schema migrations")
    options = parser.parse_args(argv)
    cfg = load_runtime_config()
    if options.existing_db:
        if not cfg.db_path.is_file():
            raise SystemExit("EXISTING_JOURNAL_REQUIRED")
    else:
        initialize(cfg.db_path)
    default_monitors = tuple(dict.fromkeys((*DEFAULT_MONITORS, *getattr(cfg, "symbols", ()))))
    monitors = tuple(x.strip() for x in os.getenv(
        "FOREX_AI_MONITOR_SYMBOLS", ",".join(default_monitors)).split(",") if x.strip())
    if not monitors or len(monitors) > 6 or any(not s.replace('.', '').replace('_', '').isalnum() or len(s) > 32 for s in monitors):
        raise ValueError("INVALID_MONITOR_SYMBOLS")
    now = datetime.now(UTC)
    try:
        provider = DecisionProvider.from_environment()
    except GateUnavailable:
        provider = None
    client = MT5Client(cfg)
    # Signal telemetry is independent; a rejected strategy config cannot
    # terminate the existing per-symbol H1 observer.
    try:
        strategy_snapshot = load_strategy_snapshot()
    except (ValueError, OSError):
        strategy_snapshot = None
    statuses: list[dict] = []
    try:
        try:
            connected = client.connect()
        except Exception:
            connected = False
        if not connected:
            for name in monitors:
                observe_unavailable(name, reason="OBSERVATION_FAILED", db_path=cfg.db_path, now_utc=now)
                statuses.append({"symbol": name, "reason_code": "OBSERVATION_FAILED"})
            return 1
        try:
            available = client.symbol_candidates(monitors)
            constants = client.constants()
            h1 = constants["H1"]
        except Exception:
            for name in monitors:
                observe_unavailable(name, reason="OBSERVATION_FAILED", db_path=cfg.db_path, now_utc=now)
                statuses.append({"symbol": name, "reason_code": "OBSERVATION_FAILED"})
            return 1
        try:
            account = client.account_info() if hasattr(client, "account_info") else None
        except Exception:
            account = None
        for name in monitors:
            actual = (
                resolve_account_symbol(name, available, account)
                if isinstance(account, dict) and account
                else resolve_symbol_strict(name, available)
            )
            if actual is None:
                observe_unavailable(name, reason="SYMBOL_UNRESOLVED", db_path=cfg.db_path, now_utc=now)
                statuses.append({"symbol": name, "reason_code": "SYMBOL_UNRESOLVED"})
                continue
            sampled_at = datetime.now(UTC)
            try:
                frames = client.bars_universe_bundle(
                    (actual,), {tf: constants[tf] for tf in ("H1", "M5", "M15") if tf in constants}, 271
                ).get(actual, {})
                rows = frames.get("H1", [])
                if not rows:
                    observe_unavailable(actual, reason="MT5_BARS_UNAVAILABLE", db_path=cfg.db_path, now_utc=now)
                    statuses.append({"symbol": actual, "reason_code": "MT5_BARS_UNAVAILABLE"})
                    continue
                tick = client.ticks_bundle((actual,)).get(actual)
                sampled_at = datetime.now(UTC)
                result = observe_symbol(actual, rows=rows, tick=tick, provider=provider, db_path=cfg.db_path,
                                        now_utc=sampled_at)
                statuses.append({"symbol": actual, "reason_code": result["reason_code"],
                                 "market_state": result["market_state"]})
                # Read-only diagnostic matrix. No candidate, execution or risk
                # functionality imports this audit. Missing M5/M15 bars -> UNKNOWN.
                if strategy_snapshot is not None:
                    try:
                        if result["market_state"] != "ACTIVE":
                            frames = {}
                        matrix = build_matrix(
                            actual, bars_by_tf=frames, snapshot=strategy_snapshot,
                            market_state=result["market_state"], now_utc=sampled_at,
                        )
                        observe_matrix(cfg.db_path, matrix)
                        # Independent, deterministic shadow-only score. Never used by
                        # scan_candidates / execute_pending / GuardedExecutionService.
                        observe_score(cfg.db_path, score_matrix(
                            matrix, regime=result, now_utc=datetime.now(UTC),
                        ))
                    except Exception as exc:
                        reason = type(exc).__name__[:64]
                        logging.warning("SIGNAL_MATRIX_OBSERVATION_FAILED %s: %s", actual, reason)
                        try:
                            log_audit_event(cfg.db_path, event_type="SIGNAL_MATRIX_OBSERVATION_FAILED",
                                            source="market_intelligence", symbol=actual, payload={"reason": reason})
                        except Exception:
                            pass  # Never interrupt independent market observation.
            except Exception:
                observe_unavailable(actual, reason="OBSERVATION_FAILED", db_path=cfg.db_path, now_utc=sampled_at)
                statuses.append({"symbol": actual, "reason_code": "OBSERVATION_FAILED"})
    finally:
        client.close()
        print(json.dumps({"component": "market_intelligence", "symbols": statuses}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
