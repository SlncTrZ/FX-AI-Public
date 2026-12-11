#!/usr/bin/env python3
"""Trusted news feed handoff (JSONL on stdin), no network crawler installed.

Usage: an independently authorized feed adapter emits JSON lines with
source, headline, url (HTTPS allowlisted domain), published_at, optional summary.
FOREX_AI_NEWS_TRUSTED_DOMAINS must explicitly list approved domains.
This command cannot trade or alter owner controls.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable, D3DecisionSafetyGate
from forex_ai.config import load_runtime_config
from forex_ai.journal.db import initialize
from forex_ai.market.news_relevance import ingest_news

MAX_LINES = 25
MAX_BYTES = 4096


def main() -> int:
    domains = {x.strip().lower() for x in
               os.getenv("FOREX_AI_NEWS_TRUSTED_DOMAINS", "").split(",") if x.strip()}
    if not domains:
        print(json.dumps({"error": "NEWS_TRUSTED_DOMAINS_NOT_CONFIGURED"}))
        return 2
    cfg = load_runtime_config()
    initialize(cfg.db_path)
    try:
        provider = DecisionProvider.from_environment()
    except GateUnavailable:
        provider = None
    results = {"received": 0, "reviewed": 0, "unavailable": 0, "rejected": 0}
    # Bounded local input; do not print headlines or provider responses.
    for line in sys.stdin:
        results["received"] += 1
        if results["received"] > MAX_LINES:
            results["rejected"] += 1
            break
        if len(line.encode("utf-8")) > MAX_BYTES:
            results["rejected"] += 1
            continue
        try:
            payload = json.loads(line)
            doc = ingest_news(
                cfg.db_path, payload=payload, provider=provider,
                trusted_domains=domains, now_utc=datetime.now(timezone.utc),
            )
            results["reviewed" if doc["status"] == "REVIEWED" else "unavailable"] += 1
        except (TypeError, ValueError, KeyError):
            results["rejected"] += 1
    print(json.dumps(results))
    return 0 if results["rejected"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
