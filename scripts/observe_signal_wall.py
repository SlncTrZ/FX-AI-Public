#!/usr/bin/env python3
"""One-minute read-only Signal Wall observation; independent of trading scanner."""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
from datetime import datetime, timezone
from time import monotonic
from typing import Callable

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable
from forex_ai.config import load_runtime_config
from forex_ai.integration.adapters import raw_tick_time_msc
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.worker_boot import initialize
from forex_ai.market.intelligence import MAX_TICK_AGE
from forex_ai.market.d3_market_evidence import build_market_evidence, observe_market_evidence
from forex_ai.market.signal_wall import build_wall, observe_wall, TIMEFRAMES, COLUMNS, metrics, closed_bars
from forex_ai.market.signal_wall_d3 import observe_review
from forex_ai.market.strategy_conditions import ResearchBudgetExhausted, observe_all, observe_snapshot
from forex_ai.strategy.config import load_strategy_snapshot
from forex_ai.mt5.client import MT5Client
from forex_ai.mt5.account_symbols import resolve_account_symbol
from forex_ai.mt5.symbols import resolve_symbol_strict
from forex_ai.runtime.market_schedule import new_entries_allowed

UTC = timezone.utc
DEFAULT_SYMBOLS = ("XAUUSD", "BTCUSD")
DEFAULT_RESEARCH_BUDGET_SECONDS = 240.0


def _seconds(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) else default


class ReviewBudget:
    def __init__(self):
        seconds = _seconds('FOREX_AI_SIGNAL_WALL_RESEARCH_BUDGET_SECONDS', DEFAULT_RESEARCH_BUDGET_SECONDS)
        self.deadline = monotonic() + max(0.0, seconds)
        self.per_review = min(60.0, max(1.0, _seconds('FOREX_AI_SIGNAL_WALL_REVIEW_TIMEOUT_SECONDS', 20.0)))

    def remaining(self) -> float:
        return max(0.0, self.deadline - monotonic())


def _receipt(db_path, symbol, phase, error):
    skipped = isinstance(error, ResearchBudgetExhausted)
    event = 'SIGNAL_WALL_RESEARCH_SKIPPED' if skipped else 'SIGNAL_WALL_RESEARCH_FAILED'
    reason = 'BUDGET_EXHAUSTED' if skipped else type(error).__name__[:64]
    try:
        log_audit_event(db_path, event_type=event, source='signal_wall', symbol=symbol,
                        payload={'symbol': symbol, 'phase': phase, 'reason': reason, 'diagnostic_only': True})
    except Exception:
        logging.warning('%s: receipt unavailable (%s, %s)', event, phase, reason)


def run(*, client, db_path, provider, monitors=DEFAULT_SYMBOLS,
        clock: Callable[[], datetime] | None = None, include_research: bool = True) -> list[dict]:
    """Read both symbols from one bounded MT5 batch before slow D3 research.

    Market freshness uses a clock captured immediately AFTER the bulk tick read,
    not one captured before bar retrieval or an earlier symbol's D3 review.
    """
    clock = clock or (lambda: datetime.now(UTC))
    snapshot = load_strategy_snapshot(allow_last_good=False)
    enabled = {key: spec.enabled for key, spec in snapshot.strategies.items()}
    available = client.symbol_candidates(monitors)
    try:
        account = client.account_info() if hasattr(client, "account_info") else None
    except Exception:
        account = None
    constants = client.constants()

    resolved: dict[str, str] = {}
    statuses: dict[str, dict] = {}
    for requested in monitors:
        actual = (resolve_account_symbol(requested, available, account)
                  if isinstance(account, dict) and account else resolve_symbol_strict(requested, available))
        if actual is None:
            statuses[requested] = {"symbol": requested, "state": "UNRESOLVED"}
        else:
            resolved[requested] = actual

    if not resolved:
        return [statuses[symbol] for symbol in monitors]

    symbols = tuple(resolved.values())
    timeframes = {tf: constants[tf] for tf in (*TIMEFRAMES, "M30") if tf in constants}
    start = time.perf_counter()
    try:
        # Existing MT5Client methods are read-only. This bounds RPyC round trips
        # to two for all symbols/timeframes (bars, then a freshly sampled tick).
        all_bars = client.bars_universe_bundle(symbols, timeframes, 270)
        ticks = client.ticks_bundle(symbols)
        sampled_at = clock().astimezone(UTC)
        fetch_latency_ms = round((time.perf_counter() - start) * 1000, 2)
    except Exception:
        # Fail closed; do not transform an unavailable broker feed into signals.
        for requested, actual in resolved.items():
            statuses[requested] = {"symbol": actual, "state": "OBSERVATION_FAILED",
                                   "reason": "MT5_BUNDLE_UNAVAILABLE"}
        return [statuses[symbol] for symbol in monitors]

    research: list[tuple[str, dict, dict, dict | None, str | None]] = []
    for requested, actual in resolved.items():
        try:
            tick = ticks.get(actual) if isinstance(ticks, dict) else None
            timestamp_ms = raw_tick_time_msc(tick)
            tick_age = (sampled_at.timestamp() * 1000 - timestamp_ms) / 1000 if timestamp_ms else None
            on_session = new_entries_allowed(sampled_at, actual)
            fresh = tick_age is not None and -2 <= tick_age <= MAX_TICK_AGE
            state = "ACTIVE" if on_session and fresh else (
                "OFF_SESSION" if not on_session else "STALE_TICK"
            )

            source = all_bars.get(actual) if isinstance(all_bars, dict) else None
            frames = source if state == "ACTIVE" and isinstance(source, dict) else {}
            wall = build_wall(actual, bars_by_tf=frames, market_state=state, now_utc=sampled_at)
            # These two fields are diagnostic audit data only, not D3/entry authority.
            wall["tick_age_seconds"] = round(tick_age, 3) if tick_age is not None else None
            wall["fetch_latency_ms"] = fetch_latency_ms
            observe_wall(db_path, wall)

            statuses[requested] = {
                "symbol": actual, "state": state,
                "tick_age_seconds": wall["tick_age_seconds"],
                "fetch_latency_ms": fetch_latency_ms,
                "complete_timeframes": sum(
                    row["cells"][0]["state"] not in ("UNKNOWN", "STALE")
                    for row in wall["timeframes"]
                ),
            }
            # Preserve extra M30 condition evidence, but never insert it into
            # the public four-timeframe Signal Wall contract.
            condition_wall = wall
            if state == "ACTIVE" and frames.get("M30"):
                try:
                    m30 = metrics(closed_bars(frames["M30"], "M30", sampled_at), "M30", sampled_at)
                    frame = {"timeframe": "M30", "cells": [
                        {"indicator": cid, **cell}
                        for (cid, _), cell in zip(COLUMNS, m30, strict=True)
                    ]}
                    condition_wall = {**wall, "timeframes": [*wall["timeframes"], frame]}
                except (KeyError, ValueError, TypeError, OverflowError):
                    pass
            # Reuse the already fetched bundle: no extra MT5 calls or tick data
            # in the D3 payload. Large OHLC packets are stored once per
            # closed-bar fingerprint; frequent snapshots hold only their ref.
            market_packet, market_ref = None, None
            if state == "ACTIVE" and isinstance(frames, dict):
                try:
                    market_packet = build_market_evidence(
                        actual, frames, as_of_utc=sampled_at,
                    )
                    if any(f.get("status") == "FRESH" for f in market_packet["timeframes"].values()):
                        market_ref = observe_market_evidence(db_path, market_packet)
                except (ValueError, TypeError, KeyError, OverflowError):
                    market_packet, market_ref = None, None
            research.append((state, wall, condition_wall, market_packet, market_ref))
        except Exception:
            statuses[requested] = {"symbol": actual, "state": "OBSERVATION_FAILED"}

    # Local condition snapshots are cheap and independent of Ollama. Persist
    # both symbols' scanner-parity evidence before any D3 research latency.
    for state, _, condition_wall, _, market_ref in research:
        if state != "ACTIVE":
            continue
        try:
            observe_snapshot(db_path, condition_wall, enabled=enabled,
                             now_utc=clock().astimezone(UTC),
                             market_evidence_ref=market_ref)
        except Exception as exc:
            _receipt(db_path, condition_wall['symbol'], 'snapshot', exc)

    if not include_research or provider is None:
        return [statuses[symbol] for symbol in monitors]

    # Give each wall a turn before any symbol's multi-condition sweep.
    budget = ReviewBudget()
    for phase in ('wall', 'conditions'):
        for state, wall, condition_wall, market_packet, _ in research:
            if phase == 'conditions' and state != 'ACTIVE':
                continue
            try:
                timeout = min(budget.per_review, budget.remaining())
                if timeout < 1.0:
                    raise ResearchBudgetExhausted
                now = clock().astimezone(UTC)
                if phase == 'wall':
                    observe_review(db_path, wall=wall, provider=provider, now_utc=now,
                                   timeout_override=timeout)
                else:
                    observe_all(db_path, condition_wall, provider, enabled=enabled, now_utc=now,
                                market_context=market_packet, timeout_override=timeout,
                                remaining=budget.remaining)
            except Exception as exc:
                _receipt(db_path, wall['symbol'], phase, exc)

    return [statuses[symbol] for symbol in monitors]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--existing-db", action="store_true", help="Use existing journal without schema migrations")
    parser.add_argument("--no-research", action="store_true", help="Fast broker/local evidence only; separate D3 worker")
    options = parser.parse_args(argv)
    cfg = load_runtime_config()
    defaults = dict.fromkeys((*DEFAULT_SYMBOLS, *getattr(cfg, "symbols", ())))
    raw = os.getenv("FOREX_AI_MONITOR_SYMBOLS", ",".join(defaults))
    monitors = tuple(s.strip() for s in raw.split(",") if s.strip())
    if not monitors or len(monitors) > 6 or any(not s.replace(".", "").replace("_", "").isalnum() or len(s) > 32 for s in monitors):
        raise ValueError("INVALID_MONITOR_SYMBOLS")
    if options.existing_db:
        if not cfg.db_path.is_file():
            raise SystemExit("EXISTING_JOURNAL_REQUIRED")
    else:
        initialize(cfg.db_path)
    try:
        provider = None if options.no_research else DecisionProvider.from_environment()
    except GateUnavailable:
        provider = None
    client = MT5Client(cfg)
    try:
        if not client.connect():
            print(json.dumps({"component": "signal_wall", "state": "BROKER_UNAVAILABLE"}))
            return 1
        statuses = run(client=client, db_path=cfg.db_path, provider=provider,
                       include_research=not options.no_research, monitors=monitors)
        print(json.dumps({"component": "signal_wall", "symbols": statuses}, separators=(",", ":")))
        return 0 if any(x.get("state") != "OBSERVATION_FAILED" for x in statuses) else 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
