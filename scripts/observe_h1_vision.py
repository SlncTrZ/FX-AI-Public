#!/usr/bin/env python3
"""Independent 5-minute H1 vision research. Never sends broker orders.

Owner-approved read-only cadence; PNG is always ephemeral in process RAM.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime,timezone

from forex_ai.advisory.ollama_safety_gate import D3DecisionSafetyGate,GateUnavailable
from forex_ai.config import load_runtime_config
from forex_ai.journal.worker_boot import initialize
from forex_ai.market.h1_vision import OllamaVision,VisionUnavailable,analyze_h1
from forex_ai.mt5.account_symbols import resolve_account_symbol
from forex_ai.mt5.client import MT5Client
from forex_ai.mt5.symbols import resolve_symbol_strict
from forex_ai.runtime.market_schedule import new_entries_allowed

DEFAULT_SYMBOLS = ("XAUUSD", "BTCUSD")
SYMBOLS = DEFAULT_SYMBOLS


def main()->int:
    try:
        vision=OllamaVision.from_environment()
    except VisionUnavailable:
        print(json.dumps({"state":"VISION_NOT_CONFIGURED"}))
        return 2
    try:
        d3=D3DecisionSafetyGate.from_environment()
    except GateUnavailable:
        d3=None
    cfg=load_runtime_config()
    defaults = dict.fromkeys((*SYMBOLS, *getattr(cfg, "symbols", ())))
    raw = os.getenv("FOREX_AI_MONITOR_SYMBOLS", ",".join(defaults))
    monitors = tuple(s.strip() for s in raw.split(",") if s.strip())
    if not monitors or len(monitors) > 6 or any(not s.replace(".", "").replace("_", "").isalnum() or len(s) > 32 for s in monitors):
        raise ValueError("INVALID_MONITOR_SYMBOLS")
    initialize(cfg.db_path)
    client=MT5Client(cfg)
    try:
        if not client.connect():
            print(json.dumps({"state":"BROKER_UNAVAILABLE"}))
            return 1
        constants=client.constants()
        if "H1" not in constants:
            print(json.dumps({"state":"H1_TIMEFRAME_UNAVAILABLE"}))
            return 1
        available = client.symbol_candidates(monitors)
        try:
            account = client.account_info() if hasattr(client, "account_info") else None
        except Exception:
            account = None
        now=datetime.now(timezone.utc)
        result={}
        for expected in monitors:
            if not new_entries_allowed(now,expected):
                result[expected]="OFF_SESSION"
                continue
            symbol=(
                resolve_account_symbol(expected,available,account)
                if isinstance(account,dict) and account
                else resolve_symbol_strict(expected,available)
            )
            if not symbol:
                result[expected]="SYMBOL_UNRESOLVED"
                continue
            try:
                raw=client.bars(symbol,constants["H1"],125) or []
                output=analyze_h1(cfg.db_path,symbol=symbol,raw_h1=raw,
                                  vision=vision,d3=d3,now_utc=datetime.now(timezone.utc))
                result[symbol]=output["status"]
            except (ValueError,VisionUnavailable,TypeError,KeyError,RuntimeError,OSError,sqlite3.Error) as exc:
                logging.warning("NO_VALID_H1_REVIEW %s: %s", symbol, type(exc).__name__)
                result[symbol]="NO_VALID_H1_REVIEW"
        print(json.dumps({"component":"h1_vision_research",
                          "states":result,"diagnostic_only":True,
                          "capture_interval_seconds":300,"image_storage":"RAM_ONLY"}))
        return 0
    finally:
        client.close()


if __name__=="__main__":
    raise SystemExit(main())
