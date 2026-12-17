"""Private local-transport HTTP control plane: Unix socket on Linux,
loopback TCP + per-boot bearer token on Windows. No LAN listener,
no credential files.

Updated: 2026-11-12 (PLAT-H03 LocalControlTransport).
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import math
import mimetypes
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from forex_ai import __version__ as PACKAGE_VERSION, release_identity
from forex_ai.config import load_execution_enabled, load_risk_profile, load_runtime_config
from forex_ai.dashboard.control import ControlDenied, arm_preflight, change_control
from forex_ai.dashboard.db_integrity import INTEGRITY_SAMPLER
from forex_ai.dashboard.error_messages import describe_reasons, with_error_message
from forex_ai.dashboard.graph import read_execution_graph
from forex_ai.dashboard.owner_controls import (
    apply_instance_config,
    assert_config_reset_isolated,
    emergency_control,
    evaluate_arm_release_gate,
    evaluate_arm_worker_ack_fence,
    read_bounded_json_body,
    validate_http_request_smuggling,
)
from forex_ai.dashboard.setup_v2 import (
    SetupDenied, read_owner_setup, apply_owner_settings,
    preview_mt5_binding, confirm_mt5_binding,
)
from forex_ai.dashboard.ticks import TickCollector, TickHub
from forex_ai.dashboard.live_account import LiveAccountCache
from forex_ai.execution.account_mode import account_mode_label
from forex_ai.journal.integration_repository import load_trading_control
from forex_ai.risk.account_guard import account_matches
from forex_ai.release_identity import RELEASE_HEADER, journal_fingerprint, read_running_bundle, release_blocker
from forex_ai.runtime.local_transport import (
    LocalControlTransport, ThreadingLoopbackServer, ThreadingUnixServer,
    control_token_valid, issue_control_token,
)
from forex_ai.runtime.ops import assess_runtime_health
from forex_ai.versioning import _TAG

UTC = timezone.utc
BASE = Path(__file__).resolve().parents[3] / "dashboard" / "assets"
BUILT_UI = BASE.parent / "ui" / "dist"
RELEASE_ROOT = BASE.parent.parent
RUNNING_BUNDLE = read_running_bundle(RELEASE_ROOT, BUILT_UI)
SOCKET = Path(os.getenv("FOREX_AI_DASHBOARD_SOCKET", f"/run/user/{getattr(os, 'getuid', lambda: 1000)()}/forex-ai-dashboard.sock"))
HOSTS = {"127.0.0.1:8765", "localhost:8765"}
SERVICES = (
    "forex-ai-observe.service", "forex-ai-candidate-scan.timer",
    "forex-ai-candidate-scan.service",
    "forex-ai-execute-pending.timer", "forex-ai-execution-reconcile.timer",
    "forex-ai-ops-health.timer", "forex-ai-db-backup.timer",
    "forex-ai-auto-live-week.timer",
)
SENSITIVE = re.compile(r"(passw|token|secret|credential|api.?key|login|server|auth|private)", re.I)
TICK_HUB = TickHub()
LIVE_ACCOUNT = LiveAccountCache()
STREAM_SLOTS = __import__('threading').BoundedSemaphore(8)
ORBITAL_STREAM_SLOTS = __import__('threading').BoundedSemaphore(2)


@contextmanager
def _db():
    """Open read-only SQLite connection and always close explicitly. 2026-11-10 16:00."""
    p = load_runtime_config().db_path
    if not p.is_file():
        raise OSError("database unavailable")
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA busy_timeout=3000")
        yield con
    finally:
        con.close()


def _safe_payload(payload: str) -> str:
    try:
        data = json.loads(payload)
        if isinstance(data, dict):
            safe = {k: v for k, v in data.items() if k in ("reason", "reasons", "status", "state", "health_state", "action", "error", "outcome_class", "decision", "reason_code", "latency_ms", "model_fingerprint")}
            return json.dumps(safe, ensure_ascii=False)[:220]
    except (ValueError, TypeError):
        pass
    return ""


def read_status() -> dict:
    cfg = load_runtime_config()
    control = load_trading_control(cfg.db_path)
    now = datetime.now(UTC)
    health = assess_runtime_health(
        cfg.db_path, now_utc=now, include_integrity_check=False
    )
    integrity = INTEGRITY_SAMPLER.observe(cfg.db_path)
    with _db() as con:
        account = con.execute("SELECT timestamp,balance,equity,margin,free_margin,currency,raw_json FROM accounts ORDER BY snapshot_id DESC LIMIT 1").fetchone()
        stats = con.execute("SELECT COUNT(*) AS n FROM order_intents_v1 WHERE state IN ('UNKNOWN','SEND_STARTED','PARTIALLY_FILLED')").fetchone()
        latest = con.execute("SELECT timestamp_utc,health_state,reason FROM runtime_heartbeats ORDER BY id DESC LIMIT 1").fetchone()
        position_count = con.execute("SELECT COUNT(*) FROM external_position_state_v1 WHERE active=1").fetchone()[0]
        cutoff_ms = int((now - timedelta(hours=24)).timestamp() * 1000)
        last_events = con.execute("SELECT COUNT(*) FROM audit_events WHERE epoch_ms > ?", (cutoff_ms,)).fetchone()[0]
    type_name, bound, age = "UNAVAILABLE", False, None
    details = None
    if account:
        try:
            raw = json.loads(account["raw_json"])
            type_name = account_mode_label(raw)
            bound = account_matches(raw)
            timestamp = datetime.fromisoformat(str(account["timestamp"])).astimezone(UTC)
            age = max(0, int((now - timestamp).total_seconds()))
        except Exception:
            type_name = "UNKNOWN"
        details = {k: account[k] for k in ("balance","equity","margin","free_margin","currency")}
    live = LIVE_ACCOUNT.snapshot()
    # Never present the last journaled $0 as a current brokerage balance:
    # only the latest valid, freshly bound MT5 account is financial truth.
    if live.get("state") == "LIVE":
        type_name, bound = live["mode"], bool(live["bound"])
        age = live["age_seconds"]
        details = {k: live.get(k) for k in ("balance", "equity", "margin", "free_margin", "currency", "level", "base_v0", "base_v0_source", "open_positions")}
    else:
        details = None
    services = read_services()
    scan_failed = any(s["unit"] == "forex-ai-candidate-scan.service"
                      and s["status"] == "failed" for s in services)
    recent_degraded = False
    with _db() as con:
        recent = con.execute(
            "SELECT timestamp_utc,health_state FROM runtime_heartbeats "
            "ORDER BY id DESC LIMIT 48"
        ).fetchall()
        cutoff = (now-timedelta(minutes=2)).isoformat()
        recent_degraded = any(
            r["health_state"] == "DEGRADED" and str(r["timestamp_utc"]) > cutoff
            for r in recent
        )
    # Infrastructure/process health and broker-market session health are not
    # the same. A normally closed XAU session does not stop the Command Center.
    fully_healthy = bool(health.healthy and integrity.healthy and not scan_failed
                         and live.get("state") == "LIVE")
    enabled = load_execution_enabled()
    return {
        "observed_at": now.isoformat(), "infrastructure": "RUNNING" if fully_healthy else "DEGRADED",
        "account": {"type": type_name, "bound": bound, "age_seconds": age,
                    "identity": live.get("identity") if live.get("state") == "LIVE" and live.get("bound") is True else None,
                    "financials": details, "financial_source": live.get("source"),
                    "financial_state": live.get("state"), "financial_reason": live.get("reason"),
                    "financial_latency_ms": live.get("latency_ms"),
                    "financial_latency_window_ms": live.get("latency_window_ms")},
        "control": {"armed": control.armed, "kill_switch": control.kill_switch, "maintenance": control.maintenance_mode,
                    "expiry": control.arm_expires_at_utc.isoformat() if control.arm_expires_at_utc else None,
                    "reason": control.reason, "entries_allowed_by_control": control.allows_new_entries(now_utc=now),
                    "execution_enabled": enabled},
        "health": {"healthy": fully_healthy,
                   "reasons": list(health.reasons)
                              + ([integrity.reason] if integrity.reason else [])
                              + (["CANDIDATE_SCANNER_FAILED"] if scan_failed else [])
                              + (["BROKER_EQUITY_STALE"] if live.get("state") != "LIVE" else []),
                   "market_reasons": ["BROKER_MARKET_SYNC_DEGRADED"] if recent_degraded else [],
                   "heartbeat_state": health.latest_heartbeat_state,
                   "heartbeat_age_seconds": health.latest_heartbeat_age_seconds, "db_integrity": integrity.db_integrity,
                   "db_integrity_state": integrity.state, "db_integrity_age_seconds": integrity.age_seconds,
                   "free_gb": round(health.free_bytes / (1024**3), 2), "unresolved_intents": health.unresolved_execution_intents},
        "metrics": {"uncertain_orders": int(stats["n"]), "external_positions": int(position_count),
                    "audit_24h": int(last_events),
                    "floating_pnl": live.get("floating_pnl") if live.get("state") == "LIVE" else None,
                    "realized_pnl_utc_day": live.get("realized_pnl_utc_day") if live.get("state") == "LIVE" else None,
                    "realized_pnl_session": live.get("realized_pnl_session") if live.get("state") == "LIVE" else None,
                    "session_pnl_state": live.get("session_pnl_state", "UNAVAILABLE") if live.get("state") == "LIVE" else "UNAVAILABLE",
                    "session_pnl_reason": live.get("session_pnl_reason") or (live.get("reason") if live.get("state") != "LIVE" else None),
                    "level": live.get("level") if live.get("state") == "LIVE" else None,
                    "base_v0": live.get("base_v0") if live.get("state") == "LIVE" else None},
        "heartbeat": dict(latest) if latest else None,
        "risk": _risk_summary(), "services": services,
        "release": _release_info(), "ticks": TICK_HUB.snapshot(),
    }


def _risk_summary() -> dict:
    try:
        p = load_risk_profile()
        return {"max_per_trade_pct": str(p.max_risk_per_trade_pct), "max_open_pct": str(p.max_total_open_risk_pct),
                "max_orders": p.max_active_orders, "max_drawdown_pct": str(p.max_drawdown_pct)}
    except Exception:
        return {}


def _release_info(manifest_path: Path | None = None) -> dict:
    import platform
    p = manifest_path or (RELEASE_ROOT / "release_manifest.json")
    try:
        d = RUNNING_BUNDLE if manifest_path is None and RUNNING_BUNDLE else json.loads(p.read_text())
        tag = d.get("release_tag")
        # A release directory timestamp or Git SHA is NEVER the product version.
        if not isinstance(tag, str) or not _TAG.fullmatch(tag):
            tag = "UNTAGGED"
        out = {
            "version": tag,
            "release_tag": tag if tag != "UNTAGGED" else None,
            "package_version": str(d.get("package_version") or PACKAGE_VERSION),
            "git_sha": str(d.get("git_sha", ""))[:12],
            "fingerprint": str(d.get("release_fingerprint", ""))[:12],
            "deployed_at": d.get("release_timestamp_utc"),
            "runtime_python": platform.python_version(),
        }
        if isinstance(d.get("dependency_lock_sha256"), str) and d.get("dependency_lock_sha256"):
            out["dependency_lock_sha256"] = str(d["dependency_lock_sha256"])[:12]
        if manifest_path is None and isinstance(RUNNING_BUNDLE, dict):
            if "release_id" in RUNNING_BUNDLE:
                out["release_id"] = RUNNING_BUNDLE["release_id"]
            if "bundle_fingerprint" in RUNNING_BUNDLE:
                out["bundle_fingerprint"] = RUNNING_BUNDLE["bundle_fingerprint"]
            if isinstance(RUNNING_BUNDLE.get("artifacts"), dict):
                out["artifact_digests"] = {
                    str(k): str(v)[:12] for k, v in RUNNING_BUNDLE["artifacts"].items()
                }
        return out
    except (OSError, TypeError, ValueError):
        return {"version": "unknown", "release_tag": None, "package_version": PACKAGE_VERSION,
                "git_sha": "", "fingerprint": "", "deployed_at": None,
                "runtime_python": platform.python_version()}


def read_services() -> list[dict]:
    try:
        run = subprocess.run(["systemctl","--user","is-active",*SERVICES], capture_output=True,
                             text=True, timeout=3, check=False)
        statuses = run.stdout.splitlines()
    except (OSError, subprocess.TimeoutExpired):
        statuses = []
    return [{"name": s.replace("forex-ai-","").replace(".service","").replace(".timer",""),
             "unit": s, "status": statuses[i] if i < len(statuses) else "unknown"} for i,s in enumerate(SERVICES)]


def read_events(params: dict) -> dict:
    source = params.get("source", ["audit"])[0]
    if source not in ("audit","system"):
        raise ControlDenied("INVALID_LOG_SOURCE", 400)
    try:
        limit = min(150, max(1, int(params.get("limit", ["60"])[0])))
    except ValueError:
        raise ControlDenied("INVALID_LIMIT", 400) from None
    with _db() as con:
        if source == "audit":
            rows = con.execute("SELECT timestamp_utc,event_type,source,symbol,payload_json FROM audit_events ORDER BY id DESC LIMIT ?",(limit,)).fetchall()
            events = [{"time":r["timestamp_utc"],"level":"AUDIT","component":r["source"],"event":r["event_type"],
                       "symbol":r["symbol"],"details":_safe_payload(r["payload_json"])} for r in rows]
        else:
            rows = con.execute("SELECT timestamp,severity,component,event_type,payload_json FROM system_events ORDER BY id DESC LIMIT ?",(limit,)).fetchall()
            events = [{"time":r["timestamp"],"level":r["severity"],"component":r["component"],"event":r["event_type"],
                       "symbol":None,"details":_safe_payload(r["payload_json"])} for r in rows]
    return {"events": events, "source": source}


def read_regimes() -> dict:
    from forex_ai.dashboard.market_projection import read_regimes as project_regimes
    return project_regimes(load_runtime_config().db_path)


MAX_MATRIX_ROWS = 64


def read_signal_matrix() -> dict:
    """Read the latest sanitized closed-candle matrix per symbol, never raw audit JSON."""
    from forex_ai.market.signal_matrix import COLUMNS, POLICY

    known_cols = tuple(k for k, _ in COLUMNS)
    matrices = []
    seen: set[str] = set()
    now = datetime.now(UTC)
    with _db() as con:
        rows = con.execute(
            "SELECT timestamp_utc,symbol,payload_json FROM audit_events "
            "WHERE event_type='SIGNAL_MATRIX_OBSERVATION' ORDER BY id DESC LIMIT 48"
        ).fetchall()
    for row in rows:
        symbol = str(row["symbol"] or "")
        if symbol in seen or len(seen) >= 6 or not symbol or len(symbol) > 32:
            continue
        try:
            raw = json.loads(row["payload_json"])
            if not isinstance(raw, dict) or raw.get("policy_version") != POLICY or raw.get("symbol") != symbol:
                continue
            observed = datetime.fromisoformat(str(raw["observed_at"])).astimezone(UTC)
            age = (now - observed).total_seconds()
            if age < -60:
                continue
            columns = raw["columns"]
            entries = raw["rows"]
            if (not isinstance(columns, list) or
                    [c.get("id") for c in columns if isinstance(c, dict)] != list(known_cols) or
                    len(columns) != len(known_cols) or not isinstance(entries, list) or
                    not 1 <= len(entries) <= MAX_MATRIX_ROWS):
                continue
            sanitized = []
            seen_strategies = set()
            stale = age > 960 or raw.get("market_state") != "ACTIVE"
            for entry in entries:
                # Rows are catalog-driven package instances; the reader validates
                # structure and uniqueness, never a hardcoded strategy-id list.
                key = entry["strategy_id"] if isinstance(entry, dict) else None
                if (not isinstance(key, str) or not 1 <= len(key) <= 80
                        or key in seen_strategies):
                    raise ValueError("INVALID_MATRIX_ROW")
                seen_strategies.add(key)
                cells = entry["cells"]
                if not isinstance(cells, list) or len(cells) != len(known_cols):
                    raise ValueError("INVALID_MATRIX_CELLS")
                clean = []
                for id_, cell in zip(known_cols, cells, strict=True):
                    if not isinstance(cell, dict) or cell.get("indicator") != id_:
                        raise ValueError("INVALID_MATRIX_INDICATOR")
                    state = cell.get("state")
                    if state not in ("BULL", "BEAR", "NEUTRAL", "UNKNOWN", "STALE", "NA"):
                        raise ValueError("INVALID_MATRIX_STATE")
                    value = cell.get("value")
                    if value is not None and (type(value) not in (int, float) or
                                              not __import__("math").isfinite(value)):
                        raise ValueError("INVALID_MATRIX_VALUE")
                    if stale and state != "NA":
                        state = "STALE"
                    clean.append({
                        "indicator": id_, "state": state,
                        "met": state in ("BULL", "BEAR"),
                        "value": value if not stale else None,
                        "core": bool(cell.get("core")),
                        "rule": str(cell.get("rule") or "")[:128],
                        "closed_utc": str(cell.get("closed_utc"))[:40] if cell.get("closed_utc") else None,
                    })
                sanitized.append({
                    "strategy_id": key, "label": str(entry.get("label") or key)[:48],
                    "timeframe": (entry["timeframe"] if isinstance(entry.get("timeframe"), str)
                                  and re.fullmatch(r"(?:MN|M|H|D|W)[1-9][0-9]*", entry["timeframe"]) else "M5"),
                    "enabled": bool(entry.get("enabled")), "eligible": bool(entry.get("eligible")),
                    "cells": clean,
                })
            matrices.append({
                "symbol": symbol, "market_state": "STALE" if stale else "ACTIVE",
                "observed_at": observed.isoformat(), "age_seconds": max(0, int(age)),
                "diagnostic_only": True, "rows": sanitized,
            })
            seen.add(symbol)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return {
        "source": "forex_ai_signal_matrix_audit", "generated_at": now.isoformat(),
        "policy_version": POLICY,
        "columns": [{"id": k, "label": k, "description": desc} for k, desc in COLUMNS],
        "matrices": matrices,
    }


def read_signal_wall() -> dict:
    """Latest strictly validated 8x14 closed-bar evidence, no raw audit fields."""
    import math
    from forex_ai.market.signal_wall import COLUMNS, TIMEFRAMES, POLICY, EVENT
    from forex_ai.market.signal_wall_d3 import EVENT as D3_EVENT, POLICY as D3_POLICY, evidence_packet

    now = datetime.now(UTC)
    keys = [k for k, _ in COLUMNS]
    results, seen = [], set()
    with _db() as con:
        records = con.execute(
            "SELECT symbol,payload_json FROM audit_events WHERE event_type=? "
            "ORDER BY id DESC LIMIT 64", (EVENT,),
        ).fetchall()
        reviews = con.execute(
            "SELECT symbol,payload_json FROM audit_events "
            "WHERE event_type IN ('DECISION_SIGNAL_WALL_REVIEW', 'SIGNAL_WALL_D3_REVIEW') "
            "ORDER BY id DESC LIMIT 64",
        ).fetchall()
    review_by_symbol = {}
    for rec in reviews:
        try:
            raw = json.loads(rec["payload_json"])
            sym = str(rec["symbol"] or "")
            if (sym not in review_by_symbol and raw.get("policy_version") == D3_POLICY
                    and raw.get("symbol") == sym and raw.get("diagnostic_only") is True
                    and raw.get("status") in ("REVIEWED", "D3_UNAVAILABLE",
                                              "INSUFFICIENT_EVENT_EVIDENCE", "MARKET_INACTIVE")):
                ts = datetime.fromisoformat(raw["observed_at"]).astimezone(UTC)
                if 0 <= (now-ts).total_seconds() <= 960:
                    review_by_symbol[sym] = raw
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    for rec in records:
        sym = str(rec["symbol"] or "")
        if not sym or len(sym) > 32 or sym in seen or len(seen) >= 6:
            continue
        try:
            data = json.loads(rec["payload_json"])
            if (not isinstance(data, dict) or data.get("policy_version") != POLICY
                    or data.get("symbol") != sym or data.get("diagnostic_only") is not True):
                continue
            observed = datetime.fromisoformat(data["observed_at"]).astimezone(UTC)
            age = (now-observed).total_seconds()
            if age < -60:
                continue
            stale = age > 960 or data.get("market_state") != "ACTIVE"
            columns = data["columns"]
            entries = data["timeframes"]
            if (not isinstance(columns, list) or
                    len(columns) != len(keys) or
                    [x.get("id") for x in columns] != keys or
                    not isinstance(entries, list) or
                    len(entries) != len(TIMEFRAMES)):
                continue
            clean_rows = []
            for entry, tf in zip(entries, TIMEFRAMES, strict=True):
                if not isinstance(entry, dict) or entry.get("timeframe") != tf:
                    raise ValueError("INVALID_WALL_TIMEFRAME")
                cells = entry.get("cells")
                if not isinstance(cells, list) or len(cells) != len(keys):
                    raise ValueError("INVALID_WALL_CELLS")
                cleaned = []
                for key, c in zip(keys, cells, strict=True):
                    if not isinstance(c, dict) or c.get("indicator") != key:
                        raise ValueError("INVALID_WALL_INDICATOR")
                    state = c.get("state")
                    if state not in ("BULL", "BEAR", "NEUTRAL", "UNKNOWN", "STALE"):
                        raise ValueError("INVALID_WALL_STATE")
                    value = c.get("value")
                    if value is not None and (type(value) not in (int, float)
                                              or not math.isfinite(value)):
                        raise ValueError("INVALID_WALL_VALUE")
                    stamp = c.get("closed_utc")
                    if stamp is not None:
                        closed = datetime.fromisoformat(stamp).astimezone(UTC)
                        if closed > now + __import__("datetime").timedelta(minutes=1):
                            raise ValueError("FUTURE_WALL_CANDLE")
                    cleaned.append({
                        "indicator": key, "state": "STALE" if stale else state,
                        "value": None if stale else value,
                        "rule": str(c.get("rule") or "")[:128],
                        "closed_utc": str(stamp)[:40] if stamp else None,
                        "pattern_present": bool(c.get("pattern_present")) if not stale else False,
                    })
                clean_rows.append({"timeframe": tf, "cells": cleaned})
            review = review_by_symbol.get(sym)
            safe_review = None
            if (review and review.get("evidence_fingerprint") == evidence_packet(data)["evidence_fingerprint"]
                    and not stale):
                choice = review.get("choice")
                conf = review.get("confidence")
                prob = review.get("choice_probability")
                valid = (choice in ("BULLISH", "BEARISH", "MIXED", "NO_SIGNAL")
                         and type(conf) in (float, int) and type(prob) in (float, int)
                         and math.isfinite(conf) and math.isfinite(prob)
                         and 0 <= conf <= 1 and 0 <= prob <= 1)
                safe_review = {
                    "status": "REVIEWED" if valid and review.get("status") == "REVIEWED"
                    else "UNAVAILABLE",
                    "choice": choice if valid and review.get("status") == "REVIEWED" else None,
                    "confidence": conf if valid and review.get("status") == "REVIEWED" else None,
                    "choice_probability": prob if valid and review.get("status") == "REVIEWED" else None,
                }
            results.append({"symbol": sym, "observed_at": observed.isoformat(),
                            "market_state": "STALE" if stale else "ACTIVE",
                            "age_seconds": max(0, int(age)), "timeframes": clean_rows,
                            "review": safe_review,
                            "diagnostic_only": True})
            seen.add(sym)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return {"source": "forex_ai_signal_wall_audit",
            "policy_version": POLICY, "generated_at": now.isoformat(),
            "columns": [{"id": k, "description": d} for k, d in COLUMNS],
            "walls": results, "diagnostic_only": True}


def read_shadow_scores() -> dict:
    """Bounded and sanitized research-only scores from immutable audit events."""
    import math
    from forex_ai.market.shadow_scoring import EVENT, POLICY, THRESHOLD, WEIGHTS

    now = datetime.now(UTC)
    response = []
    seen: set[str] = set()
    with _db() as con:
        raw_rows = con.execute(
            "SELECT timestamp_utc,symbol,payload_json FROM audit_events "
            "WHERE event_type=? ORDER BY id DESC LIMIT 48", (EVENT,),
        ).fetchall()
    for item in raw_rows:
        symbol = str(item["symbol"] or "")
        if not symbol or len(symbol) > 32 or symbol in seen or len(seen) >= 6:
            continue
        try:
            raw = json.loads(item["payload_json"])
            if not isinstance(raw, dict) or raw.get("symbol") != symbol or raw.get("policy_version") != POLICY:
                continue
            when = datetime.fromisoformat(str(raw["observed_at"])).astimezone(UTC)
            age = (now - when).total_seconds()
            if age < -60:
                continue
            stale = age > 960 or raw.get("market_state") != "ACTIVE"
            rows = raw["results"]
            if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MATRIX_ROWS:
                continue
            cleaned = []
            ids = set()
            for row in rows:
                strategy = row["strategy_id"]
                if (not isinstance(strategy, str) or not 1 <= len(strategy) <= 80
                        or strategy in ids or row.get("symbol") != symbol):
                    raise ValueError("INVALID_SHADOW_ROW")
                ids.add(strategy)
                scenarios = row["scenarios"]
                if not isinstance(scenarios, list) or len(scenarios) not in (0, 2):
                    raise ValueError("INVALID_SHADOW_SCENARIOS")
                safe_scenarios = []
                if not stale:
                    for scenario in scenarios:
                        direction = scenario.get("direction")
                        if direction not in ("BUY", "SELL") or any(
                                x.get("direction") == direction for x in safe_scenarios):
                            raise ValueError("INVALID_SHADOW_DIRECTION")
                        parts = scenario.get("components")
                        if not isinstance(parts, list) or len(parts) != len(WEIGHTS):
                            raise ValueError("INVALID_SHADOW_COMPONENTS")
                        clean_parts = []
                        for name, part in zip(WEIGHTS, parts, strict=True):
                            pts, available, maximum = (
                                part.get("points"), part.get("available"), part.get("max"))
                            if (part.get("id") != name or maximum != WEIGHTS[name] or
                                    type(pts) is not int or type(available) is not int or
                                    not 0 <= pts <= available <= maximum):
                                raise ValueError("INVALID_SHADOW_POINTS")
                            clean_parts.append({"id": name, "points": pts,
                                                "available": available, "max": maximum})
                        score = sum(p["points"] for p in clean_parts)
                        if scenario.get("score") != score or type(scenario.get("score")) is not int:
                            raise ValueError("INVALID_SHADOW_SCORE")
                        safe_scenarios.append({
                            "direction": direction, "score": score,
                            "available_points": sum(p["available"] for p in clean_parts),
                            "setup_complete": scenario.get("setup_complete") is True,
                            "components": clean_parts,
                        })
                verdict = row.get("verdict")
                if verdict not in ("STALE", "NOT_APPLICABLE", "DISABLED",
                                   "INSUFFICIENT_EVIDENCE", "NO_COMPLETE_SETUP",
                                   "SHADOW_THRESHOLD_MET", "BELOW_THRESHOLD"):
                    raise ValueError("INVALID_SHADOW_VERDICT")
                best = row.get("best_score")
                if best is not None and (type(best) is not int or not 0 <= best <= 100):
                    raise ValueError("INVALID_SHADOW_SCORE")
                if safe_scenarios and best != max(s["score"] for s in safe_scenarios):
                    raise ValueError("INVALID_SHADOW_BEST")
                if not scenarios and best is not None:
                    raise ValueError("INVALID_SHADOW_DISABLED")
                if not stale and verdict == "SHADOW_THRESHOLD_MET" and (
                        best is None or best < THRESHOLD or
                        not any(s["setup_complete"] and s["score"] == best for s in safe_scenarios)):
                    raise ValueError("INVALID_SHADOW_THRESHOLD")
                cleaned.append({
                    "strategy_id": strategy, "enabled": row.get("enabled") is True,
                    "eligible": row.get("eligible") is True,
                    "verdict": "STALE" if stale and verdict != "NOT_APPLICABLE" else verdict,
                    "best_direction": None if stale else row.get("best_direction") if row.get("best_direction") in ("BUY", "SELL") else None,
                    "best_score": None if stale else best,
                    "scenarios": safe_scenarios,
                })
            response.append({"symbol": symbol, "market_state": "STALE" if stale else "ACTIVE",
                             "observed_at": when.isoformat(), "age_seconds": max(0, int(age)),
                             "rows": cleaned, "diagnostic_only": True})
            seen.add(symbol)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return {"source": "forex_ai_shadow_score_audit",
            "generated_at": now.isoformat(), "policy_version": POLICY,
            "threshold": THRESHOLD, "weights": dict(WEIGHTS),
            "diagnostic_only": True, "scores": response}


def read_orbital_state() -> dict:
    """Read-only broker and audited signals; no new order processing."""
    from forex_ai.dashboard.orbital import read_orbital
    with _db() as con:
        return read_orbital(con, now_utc=datetime.now(UTC))


def read_news_terminal() -> dict:
    """Bounded, safe, audited news relevance for the terminal; no D3 inference here."""
    import math
    from forex_ai.market.news_relevance import EVENT, POLICY

    now = datetime.now(UTC)
    latest = {}
    with _db() as con:
        records = con.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type IN ('NEWS_DECISION_RELEVANCE', 'NEWS_D3_RELEVANCE') "
            "ORDER BY id DESC LIMIT 160",
        ).fetchall()
    for row in records:
        try:
            obj = json.loads(row["payload_json"])
            if (not isinstance(obj, dict) or obj.get("policy_version") not in (POLICY, "news-relevance-v2")
                    or obj.get("diagnostic_only") is not True):
                continue
            fp, status, headline, source = (
                obj["fingerprint"], obj["status"], obj["headline"], obj["source"]
            )
            if (not isinstance(fp, str) or len(fp) != 64 or
                    any(c not in "0123456789abcdef" for c in fp) or
                    status not in ("REVIEWED", "D3_UNAVAILABLE", "INGESTED", "RESEARCH_ONLY") or
                    not isinstance(headline, str) or not 0 < len(headline) <= 220 or
                    not isinstance(source, str) or not 0 < len(source) <= 80):
                continue
            published = datetime.fromisoformat(obj["published_at"]).astimezone(UTC)
            reviewed = datetime.fromisoformat(obj["reviewed_at"]).astimezone(UTC)
            age = (now-reviewed).total_seconds()
            if not -60 <= age <= 172800:
                continue
            story_id = obj.get("news_id")
            key = ("news", story_id) if isinstance(story_id, str) and story_id else ("legacy", fp)
            if key in latest:
                continue
            scores = obj["relevance"]
            if not isinstance(scores, dict):
                continue
            clean = {}
            for asset in ("xau", "btc", "eur"):
                if asset == "eur" and asset not in scores and status == "REVIEWED":
                    continue  # Older reviewed snapshots only scored gold and bitcoin.
                value = scores.get(asset)
                if status == "REVIEWED":
                    if (isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value)
                            or not 0 <= value <= 1):
                        raise ValueError("INVALID_NEWS_RELEVANCE")
                    clean[asset] = round(float(value), 4)
                else:
                    if value is not None:
                        raise ValueError("INVALID_UNREVIEWED_NEWS")
                    clean[asset] = None
            pass1_clean = None
            raw_pass1 = obj.get("pass1")
            if isinstance(raw_pass1, dict):
                pass1_clean = {}
                for asset in ("xau", "btc", "eur"):
                    node = raw_pass1.get(asset)
                    if not isinstance(node, dict):
                        continue
                    d_raw = str(node.get("direction") or "NONE").upper()
                    d_clean = d_raw if d_raw in ("BUY", "SELL", "NONE") else "NONE"
                    imp_raw = node.get("impact_score")
                    conf_raw = node.get("direction_confidence")
                    imp_ok = isinstance(imp_raw, (float, int)) and not isinstance(imp_raw, bool) and math.isfinite(imp_raw) and 0 <= imp_raw <= 1
                    conf_ok = isinstance(conf_raw, (float, int)) and not isinstance(conf_raw, bool) and math.isfinite(conf_raw) and 0 <= conf_raw <= 1
                    news_id = str(obj.get("news_id") or "")
                    sym = {"xau": "XAUUSD", "btc": "BTCUSD", "eur": "EURUSD"}[asset]
                    pass1_clean[asset] = {
                        "asset": sym,
                        "direction": d_clean,
                        "impact_score": round(float(imp_raw), 4) if (imp_ok and isinstance(imp_raw, (float, int))) else None,
                        "direction_confidence": round(float(conf_raw), 4) if (conf_ok and isinstance(conf_raw, (float, int))) else None,
                        "passed": bool(node.get("passed")) and status == "REVIEWED",
                        "reason": str(node.get("reason") or "")[:64],
                        "macro_flow_id": f"{news_id}:{sym}" if news_id else None,
                        "meteor_id": f"macro:{news_id}:{asset}" if news_id else None,
                    }
            item = {
                "fingerprint": fp,
                "source": source,
                "headline": headline,
                "status": status,
                "published_at": published.isoformat(),
                "reviewed_at": reviewed.isoformat(),
                "relevance": clean,
            }
            if isinstance(obj.get("news_id"), str) and obj["news_id"]:
                item["news_id"] = obj["news_id"][:64]
            if pass1_clean and status != "RESEARCH_ONLY":
                item["pass1"] = pass1_clean
            if status == "RESEARCH_ONLY" and isinstance(obj.get("research_text"), str):
                item["research_text"] = obj["research_text"][:600]
            latest[key] = item
            if len(latest) >= 36:
                break
        except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
            continue
    return {"source": "forex_ai_news_relevance_audit",
            "policy_version": POLICY, "generated_at": now.isoformat(),
            "news": sorted(latest.values(), key=lambda x: x["reviewed_at"])[-24:],
            "thresholds": {"dismiss": 0.4, "meteor": 0.7},
            "diagnostic_only": True}


def read_confluence() -> dict:
    """Read-only bounded D3 candidate score decisions; no raw model input."""
    fields = (
        "candidate_id", "strategy_id", "symbol", "regime", "score",
        "alignment_points", "value_points", "momentum_points", "trigger_points",
        "risk_multiplier", "verdict", "reason_code", "model_fingerprint",
        "input_fingerprint", "latency_ms", "policy_version",
    )
    decisions = []
    with _db() as con:
        rows = con.execute(
            "SELECT timestamp_utc,payload_json FROM audit_events "
            "WHERE event_type IN ('DECISION_CONFLUENCE_DECISION', 'D3_CONFLUENCE_DECISION') "
            "ORDER BY id DESC LIMIT 40"
        ).fetchall()
    for row in rows:
        try:
            data = json.loads(row["payload_json"])
            if not isinstance(data, dict):
                continue
            if data.get("verdict") not in ("FULL", "REDUCE", "VETO"):
                continue
            score = data.get("score")
            if type(score) is not int or not 0 <= score <= 100:
                continue
            item = {}
            for key in fields:
                value = data.get(key)
                if isinstance(value, str):
                    value = value[:512]
                elif isinstance(value, float):
                    import math
                    if not math.isfinite(value):
                        value = None
                elif value is not None and not isinstance(value, (int, bool)):
                    value = None
                item[key] = value
            item["observed_at"] = str(row["timestamp_utc"])
            decisions.append(item)
        except (ValueError, TypeError):
            continue
    return {
        "source": "forex_ai_confluence_audit",
        "generated_at": datetime.now(UTC).isoformat(),
        "decisions": decisions,
    }


def read_orders() -> dict:
    with _db() as con:
        rows = con.execute("""SELECT symbol,side,volume,state,created_at_utc,updated_at_utc,last_reason
                              FROM order_intents_v1 ORDER BY updated_at_utc DESC LIMIT 35""").fetchall()
        pos = con.execute("""SELECT symbol,side,volume,ownership,last_seen_at_utc
                             FROM external_position_state_v1 WHERE active=1
                             ORDER BY last_seen_at_utc DESC LIMIT 35""").fetchall()
    return {"orders": [dict(r) for r in rows], "positions": [dict(r) for r in pos]}


def read_equity_history(limit_points: int = 500, limit_trades: int = 60, *, now_utc: datetime | None = None) -> dict:
    """Return historical equity/balance snapshots and closed trades strictly isolated to the active account."""
    from forex_ai.journal.equity_samples import read_equity_4h_series, INTERVAL_SECONDS, HISTORY_DAYS
    from forex_ai.risk.account_guard import AccountBindingError, account_fingerprint, load_bound_fingerprint

    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    with _db() as con:
        # Historical observations remain accessible while MT5 is offline, but
        # ONLY for the owner's persisted bound account. Never use an unscoped
        # "latest account" fallback to guess what the Owner meant.
        cur_login = cur_server = cur_currency = None
        try:
            fingerprint = load_bound_fingerprint()
        except (OSError, AccountBindingError):
            fingerprint = None
        live_state = "HISTORICAL_ONLY"
        try:
            live = LIVE_ACCOUNT.snapshot()
            identity = live.get("identity")
            if (fingerprint is not None and live.get("state") == "LIVE"
                    and live.get("bound") is True and isinstance(identity, dict)
                    and account_matches(identity)
                    and account_fingerprint(identity) == fingerprint):
                cur_login = identity.get("login")
                cur_server = identity.get("server")
                cur_currency = identity.get("currency")
                live_state = "LIVE"
        except (KeyError, TypeError, ValueError):
            pass
        if fingerprint is not None and cur_login is None:
            # Recover only an identity that matches the persisted binding, even
            # when another account was observed more recently.
            identities = con.execute(
                "SELECT DISTINCT login,server,currency FROM accounts "
                "UNION SELECT DISTINCT login,server,currency FROM mt5_account_deals"
            )
            for row in identities:
                candidate = {key: row[key] for key in ("login", "server", "currency")}
                if all(candidate.values()) and account_fingerprint(candidate) == fingerprint:
                    cur_login, cur_server, cur_currency = (candidate[k] for k in ("login", "server", "currency"))
                    break

        sampled = {
            "sampling": {
                "interval_seconds": INTERVAL_SECONDS, "timezone": "UTC",
                "source_kind": "broker_account", "retention_days": HISTORY_DAYS,
                "state": "ACCOUNT_UNAVAILABLE",
            },
            "sampled_points": [], "missing_buckets": [],
        }
        if fingerprint is not None:
            try:
                sampled = read_equity_4h_series(con, fingerprint, now_utc=now)
            except sqlite3.OperationalError:
                # Old read-only journals may not yet have run the observer's
                # additive initialization. Do not relabel raw data as 4h data.
                sampled["sampling"]["state"] = "SAMPLING_UNAVAILABLE"
        sampled["sampling"]["account_state"] = live_state if fingerprint is not None else "UNBOUND"

        points = []
        try:
            p_rows = []
            if cur_login is not None:
                p_rows = con.execute("""
                    SELECT snapshot_id, timestamp, balance, equity, margin, free_margin
                    FROM accounts
                    WHERE login = ? AND server = ? AND currency = ?
                    ORDER BY snapshot_id DESC LIMIT ?
                """, (cur_login, cur_server, cur_currency, limit_points)).fetchall()

            for r in reversed(p_rows):
                points.append({
                    "id": r["snapshot_id"],
                    "time": r["timestamp"],
                    "balance": float(r["balance"] or 0.0),
                    "equity": float(r["equity"] or 0.0),
                    "margin": float(r["margin"] or 0.0),
                    "free_margin": float(r["free_margin"] or 0.0),
                })
        except Exception:
            pass

        trades = []
        bind_baseline = None
        minute_trade_points = []
        minute_history_state = "BASELINE_UNAVAILABLE"
        trade_history = {"state": "AVAILABLE" if cur_login is not None else "UNAVAILABLE",
                         "reason": None if cur_login is not None else "ACCOUNT_IDENTITY_UNAVAILABLE"}
        try:
            t_rows = []
            if cur_login is not None:
                # Moving weighted-average inventory: each exit deal consumes
                # its share of remaining entry costs, never future scale-ins.
                # Read the full account ledger before applying the display limit.
                ledger = con.execute("""
                    SELECT a.ticket,
                           a.order_ticket AS order_ticket,
                           a.time, a.time_msc, a.type,
                           a.entry AS entry,
                           a.magic AS magic,
                           a.position_id AS position_id,
                           a.symbol AS symbol,
                           a.volume AS volume,
                           a.price AS price,
                           a.reason AS reason,
                           a.comment AS comment,
                           a.profit AS account_profit, a.commission AS account_commission,
                           a.swap AS account_swap, a.fee AS account_fee
                    FROM mt5_account_deals a
                    WHERE a.login = ? AND a.server = ? AND a.currency = ?
                    ORDER BY COALESCE(a.time_msc, a.time * 1000), a.ticket
                """, (cur_login, cur_server, cur_currency)).fetchall()
                inventory = {}
                all_exit_deals = []
                unverified_trade_times = []
                for deal in ledger:
                    if deal['type'] not in (0, 1):
                        continue
                    if not deal['symbol'] or not deal['position_id'] or not deal['volume'] or not deal['price'] or deal['entry'] not in (0, 1, 3):
                        unverified_trade_times.append(deal['time_msc'] or (deal['time'] or 0) * 1000)
                        continue
                    key = (deal["position_id"], deal["symbol"])
                    state = inventory.setdefault(key, dict(volume=0., value=0., cost=0., time=0, side=None))
                    volume = float(deal["volume"] or 0)
                    stamp = deal["time_msc"] or (deal["time"] or 0) * 1000
                    costs = sum(float(deal["account_" + k] or 0) for k in ("commission", "swap", "fee"))
                    if deal["entry"] == 0:
                        if not state["volume"]:
                            state["time"], state["side"] = stamp, deal["type"]
                        state["volume"] += volume
                        state["value"] += volume * float(deal["price"] or 0)
                        state["cost"] += costs
                    elif deal["entry"] in (1, 3):  # OUT / OUT_BY, one statistic per exit deal
                        available = state["volume"]
                        fraction = min(volume / available, 1.) if available > 0 else 0.
                        allocated = state["cost"] * fraction
                        row = dict(deal)
                        row.update(side="BUY" if (state["side"] == 0 if available else deal["type"] == 1) else "SELL",
                                   price_open=state["value"] / available if available else 0.,
                                   price_close=deal["price"], open_time_msc=state["time"], close_time_msc=stamp,
                                   profit=deal["account_profit"], commission=deal["account_commission"],
                                   swap=deal["account_swap"], fee=deal["account_fee"],
                                   entry_cost_allocation=allocated,
                                   net_profit=(float(deal["account_profit"] or 0) + costs + allocated
                                               if available + 1e-9 >= volume > 0 else None),
                                   net_state="AVAILABLE" if available + 1e-9 >= volume > 0 else "ENTRY_HISTORY_UNAVAILABLE")
                        row["position_closed"] = available > 0 and abs(available - volume) <= 1e-9
                        all_exit_deals.append(row)
                        state["volume"] *= 1 - fraction
                        state["value"] *= 1 - fraction
                        state["cost"] *= 1 - fraction
                t_rows = list(reversed(all_exit_deals))[:limit_trades]

                has_coverage = False
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mt5_account_deal_coverage'").fetchone():
                    has_coverage = con.execute(
                        "SELECT 1 FROM mt5_account_deal_coverage WHERE login=? AND server=? AND currency=? LIMIT 1",
                        (cur_login, cur_server, cur_currency),
                    ).fetchone() is not None
                if not has_coverage and not all_exit_deals and not unverified_trade_times:
                    trade_history = {"state": "UNAVAILABLE", "reason": "HISTORY_COVERAGE_UNAVAILABLE"}
                elif unverified_trade_times:
                    trade_history = {"state": "PARTIAL", "reason": "UNVERIFIED_DEAL_GEOMETRY"}

                binding = con.execute(
                    "SELECT timestamp_utc, payload_json FROM audit_events "
                    "WHERE event_type='ACCOUNT_BOUND' AND entity_id=? "
                    "AND julianday(timestamp_utc)<=julianday(?) ORDER BY epoch_ms DESC, id DESC LIMIT 1",
                    (fingerprint, now.isoformat()),
                ).fetchone()
                if binding:
                    payload = json.loads(binding["payload_json"])
                    amount = payload.get("balance")
                    if type(amount) in (float, int) and math.isfinite(amount):
                        bind_baseline = float(amount)
                        minute_history_state = "AVAILABLE" if (has_coverage or all_exit_deals or unverified_trade_times) else "UNAVAILABLE"
                        bound_at = datetime.fromisoformat(binding["timestamp_utc"]).astimezone(UTC)
                        bound_ms = int(bound_at.timestamp() * 1000)
                        minute_trade_points.append({
                            "minute_epoch": 0, "minute_utc": None, "trades_in_minute": 0,
                            "cumulative_trades": 0, "minute_net_pnl": 0.0, "cumulative_pnl": 0.0,
                            "balance": bind_baseline, "observed_balance": bind_baseline,
                            "observed_equity": payload.get("equity"),
                        })
                        minute_buckets = {}
                        for deal in all_exit_deals:
                            stamp = deal["close_time_msc"]
                            if bound_ms <= stamp <= int(now.timestamp() * 1000):
                                minute_buckets.setdefault(stamp // 60000 * 60, []).append(deal)
                        first_unknown = min((stamp for stamp in unverified_trade_times
                                             if bound_ms <= stamp <= int(now.timestamp() * 1000)), default=None)
                        if first_unknown is not None:
                            minute_history_state = "PARTIAL"
                        cum_trades = 0
                        cum_pnl = 0.0
                        for minute, deals in sorted(minute_buckets.items()):
                            if (first_unknown is not None and first_unknown < (minute + 60) * 1000
                                    or any(deal["net_profit"] is None for deal in deals)):
                                minute_history_state = "PARTIAL"
                                break
                            count = sum(deal["position_closed"] for deal in deals)
                            pnl = sum(deal["net_profit"] for deal in deals)
                            cum_trades += count
                            cum_pnl += pnl
                            minute_at = datetime.fromtimestamp(minute, tz=UTC)
                            last_at = datetime.fromtimestamp(deals[-1]["close_time_msc"] / 1000, tz=UTC)
                            obs = con.execute(
                                "SELECT balance, equity FROM accounts WHERE login=? AND server=? AND currency=? "
                                "AND julianday(timestamp)>=julianday(?) AND julianday(timestamp)<julianday(?) "
                                "AND julianday(timestamp)<=julianday(?) ORDER BY julianday(timestamp), snapshot_id LIMIT 1",
                                (cur_login, cur_server, cur_currency, last_at.isoformat(),
                                 (minute_at + timedelta(minutes=1)).isoformat(), now.isoformat()),
                            ).fetchone()
                            minute_trade_points.append({
                                "minute_epoch": minute, "minute_utc": minute_at.isoformat(),
                                "trades_in_minute": count, "cumulative_trades": cum_trades,
                                "minute_net_pnl": round(pnl, 2), "cumulative_pnl": round(cum_pnl, 2),
                                "balance": round(bind_baseline + cum_pnl, 2),
                                "observed_balance": obs["balance"] if obs else None,
                                "observed_equity": obs["equity"] if obs else None,
                            })

            for r in t_rows:
                trades.append({
                    "ticket": r["ticket"],
                    "position_id": r["position_id"],
                    "symbol": r["symbol"],
                    "side": r["side"],
                    "volume": float(r["volume"] or 0.0),
                    "price_open": float(r["price_open"] or 0.0),
                    "price_close": float(r["price_close"] or 0.0),
                    "open_time_ms": int(r["open_time_msc"] or 0),
                    "close_time_ms": int(r["close_time_msc"] or 0),
                    "profit": float(r["profit"] or 0.0),
                    "commission": float(r["commission"] or 0.0),
                    "swap": float(r["swap"] or 0.0),
                    "fee": float(r["fee"] or 0.0),
                    "entry_cost_allocation": r["entry_cost_allocation"],
                    "net_profit": r["net_profit"],
                    "net_state": r["net_state"],
                    "comment": str(r["comment"] or ""),
                })
        except Exception:
            trades = []
            trade_history = {"state": "UNAVAILABLE", "reason": "LEDGER_READ_FAILED"}
            minute_trade_points = []
            minute_history_state = "UNAVAILABLE"

    return {
        "source": "forex_ai_equity_history",
        "account": {"login": cur_login, "server": cur_server, "currency": cur_currency} if cur_login else None,
        "generated_at": now.isoformat(),
        **sampled,
        "points": points,
        "trades": trades,
        "trade_history": trade_history,
        "bind_baseline": bind_baseline,
        "minute_trade_points": minute_trade_points,
        "minute_history_state": minute_history_state,
        "count_points": len(points),
        "count_trades": len(trades),
        "trade_statistics_unit": "EXIT_DEAL",
        "entry_cost_method": "REMAINING_VOLUME_WEIGHTED_AVERAGE",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ForexAIOperator/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # No request body, account identity or secret should reach service logs.
        pass

    def _send(self, code: int, payload: bytes, mime: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, code: int, data: dict):
        payload = with_error_message(code, data)
        self._send(code, json.dumps(payload, ensure_ascii=False, default=str).encode())

    def _trusted_host(self) -> bool:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            return False
        if hosts[0] in HOSTS:
            return True
        transport = getattr(self.server, "control_transport", None)
        return transport is not None and hosts[0] == transport.host_header

    def _loopback_authorized(self) -> bool:
        """Bearer check for TCP loopback connections (PLAT-H03).

        Unix-socket connections are bound to the OS principal by the
        socket file (0600, private dir) and need no bearer. A TCP
        loopback connection is reachable by any local process, so it
        must present the per-boot token the server issued into the
        owner-only token file — when the server has one. serve()
        always issues that token on the loopback branch, so every
        production TCP dashboard requires the bearer. A server with
        no token configured (direct TCPServer use, e.g. the p8
        handler tests) has no authentication scheme to enforce and
        keeps the pre-H03 behaviour; denying it would only mask the
        Handler's own validation errors (400/409/413) behind a 401.
        """
        if not isinstance(self.connection.getsockname(), tuple):
            return True
        token = getattr(self.server, "control_token", None)
        if not token:
            return True
        presented = self.headers.get("Authorization") or ""
        scheme, _, value = presented.partition(" ")
        return scheme.lower() == "bearer" and control_token_valid(value, token)

    def _valid_post_headers(self) -> bool:
        """Require single exact Origin, action header, JSON content type, and same-origin Fetch site. 2026-11-10 16:00."""
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            return False
        host = hosts[0]
        origins = self.headers.get_all("Origin", [])
        actions = self.headers.get_all("X-Forex-AI-Action", [])
        ctypes = self.headers.get_all("Content-Type", [])
        fetches = self.headers.get_all("Sec-Fetch-Site", [])
        return (
            len(origins) == 1
            and origins[0] == "http://" + host
            and len(actions) == 1
            and actions[0] == "operator-v1"
            and len(ctypes) == 1
            and ctypes[0].split(";")[0].strip().lower() == "application/json"
            and (not fetches or (len(fetches) == 1 and fetches[0] in ("same-origin", "none")))
        )

    def _stream_orbital(self):
        """Read-only SSE invalidation stream: send only when audited nodes change.

        One private owner dashboard, at most two watchers. No made-up signals,
        no DB writes, no trading authority, no per-client busy loop.
        """
        if not ORBITAL_STREAM_SLOTS.acquire(blocking=False):
            return self._json(429, {"error": "MAX_ORBITAL_CLIENTS"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            previous = None
            heartbeat = time.monotonic()
            while True:
                try:
                    snapshot = read_orbital_state()
                    # Timestamp changes every read: compare audited nodes only.
                    identity = json.dumps(snapshot["nodes"], separators=(",", ":"), sort_keys=True)
                    if identity != previous:
                        previous = identity
                        self.wfile.write(b"event: orbital\ndata: " +
                                         json.dumps(snapshot, separators=(",", ":")).encode() + b"\n\n")
                        self.wfile.flush()
                        heartbeat = time.monotonic()
                    elif time.monotonic() - heartbeat >= 12:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        heartbeat = time.monotonic()
                except (sqlite3.Error, OSError):
                    # Transient DB errors should surface as unavailable; reconnect.
                    self.close_connection = True
                    try:
                        self.wfile.write(b"event: error\ndata: {}\n\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                    break
                time.sleep(.8)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            ORBITAL_STREAM_SLOTS.release()

    def _stream_ticks(self):
        """SSE uses bounded in-memory fanout; slow browsers get reset/gap markers."""
        if not STREAM_SLOTS.acquire(blocking=False):
            return self._json(429, {"error": "MAX_STREAM_CLIENTS"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            raw_cursor = self.headers.get("Last-Event-ID", "")
            TICK_HUB.request_ticks()
            try:
                cursor = int(raw_cursor) if raw_cursor else TICK_HUB.snapshot(include_history=True)["latest_id"]
                if cursor < 0:
                    cursor = 0
            except ValueError:
                cursor = TICK_HUB.snapshot(include_history=True)["latest_id"]
            # Snapshot has no ID: it is not a replayable market event.
            snapshot = TICK_HUB.snapshot(include_history=True)
            if cursor > snapshot["latest_id"]:
                # Source restarted and the browser retained an event ID from
                # the previous process. It must not wait for an old cursor.
                self.wfile.write(b"event: gap\ndata: " + json.dumps({
                    "reason": "STREAM_RESTART", "snapshot": snapshot,
                }).encode() + b"\n\n")
                cursor = snapshot["latest_id"]
            self.wfile.write(b"event: snapshot\ndata: " + json.dumps(snapshot).encode() + b"\n\n")
            self.wfile.flush()
            while True:
                events, gap = TICK_HUB.wait_after(cursor, timeout=8)
                if gap:
                    snapshot = TICK_HUB.snapshot(include_history=True)
                    self.wfile.write(b"event: gap\ndata: " + json.dumps({
                        "reason": "CLIENT_BUFFER_OVERRUN", "snapshot": snapshot,
                    }).encode() + b"\n\n")
                    cursor = max(0, snapshot["latest_id"]-len(events))
                if not events:
                    self.wfile.write(b": heartbeat\n\n")
                for event in events:
                    cursor = event["id"]
                    payload = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
                    self.wfile.write(f"id: {cursor}\nevent: {event['type']}\ndata: {payload}\n\n".encode())
                self.wfile.flush()
                TICK_HUB.request_ticks()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            STREAM_SLOTS.release()

    def do_GET(self):
        if not self._trusted_host():
            return self._json(403, {"error":"UNTRUSTED_HOST"})
        if not self._loopback_authorized():
            return self._json(401, {"error":"CONTROL_TOKEN_REQUIRED"})
        try:
            validate_http_request_smuggling(self.headers, method="GET")
        except ControlDenied as exc:
            self.close_connection = True
            return self._json(exc.status, {"error": exc.reason})
        path = urlsplit(self.path)
        # Prefer the compiled React UI; keep the existing standalone operator
        # interface as an explicit fallback for releases without a frontend build.
        if BUILT_UI.joinpath("index.html").is_file() and (
            path.path == "/" or path.path == "/app" or
            (path.path.startswith("/assets/") and path.path not in ("/assets/app.css", "/assets/app.js"))
        ):
            rel = "index.html" if path.path in ("/", "/app") else path.path.lstrip("/")
            asset = (BUILT_UI / rel).resolve()
            if not asset.is_relative_to(BUILT_UI.resolve()) or not asset.is_file():
                return self._json(404, {"error":"STATIC_ASSET_NOT_FOUND"})
            mime = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
            return self._send(200, asset.read_bytes(), mime + "; charset=utf-8" if
                              mime in ("text/html", "text/css", "application/javascript", "text/javascript") else mime)
        files = {"/":"index.html","/assets/app.css":"app.css","/assets/app.js":"app.js"}
        if path.path in files:
            name = files[path.path]
            try:
                payload = (BASE / name).read_bytes()
            except OSError:
                return self._json(503, {"error":"STATIC_ASSET_MISSING"})
            return self._send(200, payload, "text/html; charset=utf-8" if name.endswith(".html") else
                              "text/css; charset=utf-8" if name.endswith(".css") else "application/javascript; charset=utf-8")
        try:
            if path.path == "/api/stream/ticks":
                return self._stream_ticks()
            if path.path == "/api/stream/orbital":
                return self._stream_orbital()
            if path.path == "/api/ticks":
                TICK_HUB.request_ticks()
                return self._json(200, TICK_HUB.snapshot(include_history=True))
            if path.path == "/api/graph":
                query = parse_qs(path.query)
                try:
                    n = int(query.get("limit", ["110"])[0])
                    if n < 1 or n > 180:
                        raise ValueError
                except ValueError:
                    return self._json(400, {"error": "GRAPH_LIMIT_OUT_OF_RANGE"})
                return self._json(200, read_execution_graph(load_runtime_config().db_path, limit=n))
            if path.path == "/api/economic-calendar":
                from forex_ai.macro.calendar_snapshot import status as calendar_status

                return self._json(200, calendar_status(datetime.now(UTC)))
            if path.path == "/api/observation-health":
                from forex_ai.dashboard.observation_health import read_observation_health
                return self._json(200, read_observation_health(load_runtime_config().db_path))
            if path.path == "/api/release":
                return self._json(200, {**_release_info(), "pid": os.getpid(),
                                        "journal_fingerprint": journal_fingerprint(load_runtime_config().db_path)})
            if path.path == "/api/status":
                TICK_HUB.request_ticks()
                return self._json(200, read_status())
            if path.path == "/api/owner/setup":
                return self._json(200, read_owner_setup())
            if path.path == "/api/owner/execution-switch":
                from forex_ai.config import execution_switch_status
                return self._json(200, execution_switch_status())
            if path.path == "/api/owner/auto-update":
                from forex_ai.dashboard.auto_update import read_auto_update_status
                status = read_auto_update_status()
                receipt = status.get("last_receipt")
                if isinstance(receipt, dict) and isinstance(receipt.get("reason"), str) and receipt["reason"]:
                    status = {**status, "last_receipt": {
                        **receipt, "reason_details": describe_reasons([receipt["reason"]]),
                    }}
                return self._json(200, {**status, "reason_details": describe_reasons(status["blockers"])})
            if path.path == "/api/owner/mt5-preview":
                return self._json(200, preview_mt5_binding())
            if path.path == "/api/owner/close-all":
                from forex_ai.dashboard.close_all import preview_close_all
                return self._json(200, preview_close_all())
            if path.path == "/api/owner/services":
                from forex_ai.dashboard.service_control import list_managed_services
                return self._json(200, list_managed_services())
            if path.path == "/api/owner/providers":
                from forex_ai.dashboard.provider_settings import read_provider_settings
                return self._json(200, read_provider_settings())
            if path.path == "/api/owner/telegram-bot":
                from forex_ai.notifications.bot_api import read_bot_settings
                return self._json(200, read_bot_settings())
            if path.path == "/api/events":
                return self._json(200, read_events(parse_qs(path.query)))
            if path.path == "/api/orders":
                return self._json(200, read_orders())
            if path.path == "/api/equity-history":
                return self._json(200, read_equity_history())
            if path.path == "/api/regimes":
                return self._json(200, read_regimes())
            if path.path == "/api/confluence":
                return self._json(200, read_confluence())
            if path.path == "/api/condition-confluence":
                from forex_ai.dashboard.market_projection import read_condition_confluence
                return self._json(200, read_condition_confluence(load_runtime_config().db_path))
            if path.path == "/api/research-events":
                from forex_ai.dashboard.market_projection import read_research_events
                query = parse_qs(path.query)
                values = query.get("since", ["0"])
                if set(query) != {"since"} or len(values) != 1:
                    return self._json(400, {"error": "INVALID_CURSOR"})
                if not values[0].isdigit() or len(values[0]) > 18:
                    return self._json(400, {"error": "INVALID_CURSOR"})
                threshold = 0.5
                ui_config = BUILT_UI / "assets" / "configUI.json"
                if ui_config.is_file():
                    try:
                        threshold = json.loads(ui_config.read_text(encoding="utf-8")
                                               ).get("news", {}).get("meteorThreshold", 0.5)
                    except (OSError, ValueError, AttributeError):
                        return self._json(503, {"error": "NEWS_POLICY_UNAVAILABLE"})
                if (type(threshold) not in (float, int) or not math.isfinite(threshold)
                        or not 0 <= threshold <= 1):
                    return self._json(503, {"error": "NEWS_POLICY_UNAVAILABLE"})
                return self._json(200, read_research_events(
                    load_runtime_config().db_path, since=int(values[0]),
                    news_threshold=float(threshold)))
            if path.path == "/api/signal-matrix":
                return self._json(200, read_signal_matrix())
            if path.path == "/api/signal-wall":
                return self._json(200, read_signal_wall())
            if path.path == "/api/shadow-scores":
                return self._json(200, read_shadow_scores())
            if path.path == "/api/news":
                return self._json(200, read_news_terminal())
            if path.path == "/api/orbital":
                return self._json(200, read_orbital_state())
            if path.path == "/api/experience":
                from forex_ai.research.experience_memory import read_experience
                query = parse_qs(path.query)
                candidate_id = query.get("candidate_id", [None])[0]
                if (not isinstance(candidate_id, str) or
                        not 1 <= len(candidate_id) <= 128 or
                        len(query.get("candidate_id", [])) != 1 or
                        set(query) != {"candidate_id"}):
                    return self._json(400, {"error": "INVALID_EXPERIENCE_QUERY"})
                try:
                    return self._json(200, read_experience(
                        load_runtime_config().db_path, candidate_id))
                except ValueError:
                    return self._json(400, {"error": "INVALID_EXPERIENCE_INPUT"})
            if path.path == "/api/visual-history":
                from forex_ai.dashboard.visual_history import read_visual_history
                return self._json(200, read_visual_history())
            if path.path == "/api/strategy-ranking":
                from forex_ai.dashboard.strategy_ranking import read_bound_strategy_ranking
                return self._json(200, read_bound_strategy_ranking(load_runtime_config()))
            if path.path == "/api/strategies":
                from forex_ai.dashboard.strategy_controls import read_strategy_controls
                return self._json(200, read_strategy_controls(db_path=load_runtime_config().db_path))
            if path.path == "/api/owner/steward-config":
                from forex_ai.learning.steward_config import read_steward_projection
                query = parse_qs(path.query)
                if not set(query) <= {"page", "page_size"}:
                    return self._json(400, {"error": "INVALID_STEWARD_HISTORY_QUERY"})
                try:
                    if any(len(query.get(key, [])) != 1 for key in ("page", "page_size") if key in query):
                        raise ValueError("INVALID_STEWARD_HISTORY_QUERY")
                    page = int(query.get("page", ["1"])[0])
                    page_size = int(query.get("page_size", ["25"])[0])
                    return self._json(200, read_steward_projection(
                        load_runtime_config().db_path, page=page, page_size=page_size,
                    ))
                except ValueError:
                    return self._json(400, {"error": "INVALID_STEWARD_HISTORY_QUERY"})
            if path.path == "/api/owner/controls":
                from forex_ai.dashboard.strategy_controls import read_execution_readiness, read_strategy_controls
                db_path = load_runtime_config().db_path
                controls = read_strategy_controls(db_path=db_path)
                readiness = read_execution_readiness(db_path=db_path)
                return self._json(200, {
                    "controls": controls,
                    "readiness": {**readiness, "reason_details": describe_reasons(readiness["reasons"])},
                    "release": _release_info(),
                })
            if path.path == "/api/execution-workflow":
                from forex_ai.dashboard.execution_workflow import read_bound_execution_workflow
                return self._json(200, read_bound_execution_workflow(load_runtime_config()))
            if path.path == "/api/execution-readiness":
                from forex_ai.dashboard.strategy_controls import read_execution_readiness
                readiness = read_execution_readiness(db_path=load_runtime_config().db_path)
                return self._json(200, {**readiness, "reason_details": describe_reasons(readiness["reasons"])})
            if path.path == "/api/preflight":
                result = arm_preflight()
                return self._json(200, {
                    "account_type": result.account_type, "ready": result.ready,
                    "reasons": list(result.reasons), "reason_details": describe_reasons(result.reasons),
                })
            if path.path == "/api/portfolio-compliance":
                return self._json(200, _read_portfolio_compliance(load_runtime_config().db_path))
            return self._json(404, {"error":"NOT_FOUND"})
        except SetupDenied as exc:
            return self._json(exc.status, {"error":exc.reason})
        except ControlDenied as exc:
            return self._json(exc.status, {"error":exc.reason})
        except Exception:
            return self._json(503, {"error":"READ_UNAVAILABLE"})

    def do_POST(self):
        self.close_connection = True
        if not self._trusted_host():
            return self._json(403, {"error":"UNTRUSTED_HOST"})
        if not self._loopback_authorized():
            return self._json(401, {"error":"CONTROL_TOKEN_REQUIRED"})
        if not self._valid_post_headers():
            return self._json(403, {"error":"ORIGIN_OR_CSRF_CHECK_FAILED"})
        try:
            path = urlsplit(self.path).path
            news_ingest = path == "/api/news/ingest"
            provider_route = path in ("/api/owner/providers", "/api/owner/providers/test")
            raw_body, data = read_bounded_json_body(
                self.headers, self.rfile,
                max_bytes=250 * 1024 if news_ingest else (16384 if provider_route else 2048),
            )
            if news_ingest:
                from forex_ai.macro.news_ingest import IngestError, ingest_news
                try:
                    result = ingest_news(load_runtime_config().db_path, data)
                except IngestError as exc:
                    return self._json(exc.status, {"error": exc.code})
                return self._json(202, result)
            versions = self.headers.get_all(RELEASE_HEADER, [])
            supplied_release = versions[0] if len(versions) == 1 else None

            if path in ("/api/control/disarm", "/api/control/kill"):
                # Emergency DISARM/KILL must always succeed for authenticated owner
                # even under stale CAS, stale UI release, cutover, or pending ACK.
                action = path.removeprefix("/api/control/")
                result = emergency_control(action, data, executor=change_control)
                return self._json(200, {"ok": True, "result": result})

            if path == "/api/control/arm":
                assert_config_reset_isolated(data, context="arm")
                arm_blocker = evaluate_arm_release_gate(
                    bundle=RUNNING_BUNDLE,
                    release_info=_release_info(),
                    supplied_release=supplied_release,
                    cutover_exists=release_identity.cutover_marker().exists(),
                )
                if arm_blocker:
                    return self._json(arm_blocker[0], {"ok": False, "error": arm_blocker[1]})
                # change_control holds the config lock across revision/ACK validation
                # and persistence, including callers outside HTTP.
                result = change_control("arm", data)
                return self._json(200, {"ok": True, "result": result})

            blocker = release_blocker(RUNNING_BUNDLE, path, supplied_release)
            if blocker:
                status, reason = blocker
                return self._json(status, {"ok": False, "error": reason})
            if path == "/api/owner/close-all":
                from forex_ai.dashboard.close_all import close_all
                return self._json(200, {"ok": True, "result": close_all(data, db_path=load_runtime_config().db_path)})
            if path == "/api/owner/settings":
                return self._json(200, {"ok": True, "result": apply_owner_settings(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/execution-switch":
                from forex_ai.dashboard.execution_switch import apply_execution_switch
                return self._json(200, {"ok": True, "result": apply_execution_switch(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/auto-update":
                from forex_ai.dashboard.auto_update import apply_auto_update
                return self._json(200, {"ok": True, "result": apply_auto_update(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/mt5-bind":
                return self._json(200, {"ok": True, "result": confirm_mt5_binding(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/mt5-switch":
                from forex_ai.dashboard.setup_v2 import switch_mt5_account_from_owner
                return self._json(200, {"ok": True, "result": switch_mt5_account_from_owner(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/mt5-login":
                from forex_ai.dashboard.setup_v2 import login_mt5_account
                from forex_ai.execution.locking import LockAcquisitionError, file_lock
                from forex_ai.risk.account_guard import DEFAULT_FINGERPRINT_PATH
                binding = DEFAULT_FINGERPRINT_PATH
                try:
                    with file_lock(binding.with_name(binding.name + ".setup.lock"), blocking=False):
                        result = login_mt5_account(data, db_path=load_runtime_config().db_path)
                except LockAcquisitionError as exc:
                    raise SetupDenied("MT5_ACCOUNT_OPERATION_BUSY", 409) from exc
                return self._json(200, {"ok": True, "result": result})
            if path == "/api/owner/mt5-algo-trading":
                from forex_ai.dashboard.setup_v2 import set_mt5_algo_trading_from_owner
                return self._json(200, {"ok": True, "result": set_mt5_algo_trading_from_owner(data)})
            if path == "/api/owner/service-control":
                from forex_ai.dashboard.service_control import execute_service_action
                return self._json(200, {"ok": True, "result": execute_service_action(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/service-active-all":
                from forex_ai.dashboard.service_control import activate_all_managed_services
                return self._json(200, {"ok": True, "result": activate_all_managed_services(
                    db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/telegram-test":
                from forex_ai.dashboard.setup_v2 import send_owner_test_telegram
                return self._json(200, {"ok": True, "result": send_owner_test_telegram(data)})
            if path == "/api/owner/telegram-bot":
                from forex_ai.dashboard.setup_v2 import save_owner_telegram_bot
                return self._json(200, {"ok": True, "result": save_owner_telegram_bot(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/providers":
                from forex_ai.dashboard.provider_settings import save_provider_settings
                return self._json(200, {"ok": True, "result": save_provider_settings(
                    data, db_path=load_runtime_config().db_path,
                )})
            if path == "/api/owner/providers/test":
                from forex_ai.dashboard.provider_settings import test_provider_draft
                return self._json(200, {"ok": True, "result": test_provider_draft(data)})
            if path == "/api/visual-receipts":
                from forex_ai.dashboard.visual_history import record_visual_receipt
                return self._json(200, {"ok": True, "result": record_visual_receipt(data)})
            if path == "/api/strategy-mode":
                from forex_ai.dashboard.strategy_controls import change_strategy_mode
                assert_config_reset_isolated(data, context="config")
                if "verify_ack" in data and data["verify_ack"] is not True:
                    return self._json(400, {"ok": False, "error": "WORKER_ACK_REQUIRED"})
                return self._json(200, {"ok": True, "result": change_strategy_mode(
                    data,db_path=load_runtime_config().db_path,verify_ack=True)})
            if path == "/api/owner/instance-config":
                instance_blocker = release_blocker(RUNNING_BUNDLE, path, supplied_release)
                if instance_blocker:
                    return self._json(instance_blocker[0], {"ok": False, "error": instance_blocker[1]})
                if "verify_ack" in data and data["verify_ack"] is not True:
                    return self._json(400, {"ok": False, "error": "WORKER_ACK_REQUIRED"})
                return self._json(200, {"ok": True, "result": apply_instance_config(
                    data, db_path=load_runtime_config().db_path, raw_size=len(raw_body),
                    verify_ack=True,
                )})
            if not path.startswith("/api/control/"):
                return self._json(404, {"error":"NOT_FOUND"})
            action = path.removeprefix("/api/control/")
            if action == "reset_session":
                assert_config_reset_isolated(data, context="reset")
            result = change_control(action, data)
            return self._json(200, {"ok":True, "result":result})
        except SetupDenied as exc:
            payload = {"ok": False, "error": exc.reason}
            if exc.details:
                payload["details"] = exc.details
            return self._json(exc.status, payload)
        except ControlDenied as exc:
            return self._json(exc.status, {"ok":False, "error":exc.reason})
        except (ValueError, TypeError):
            return self._json(400, {"error":"INVALID_JSON"})
        except Exception:
            return self._json(503, {"error":"CONTROL_UNAVAILABLE"})


def _read_portfolio_compliance(db_path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Read bounded LIVE Portfolio and Fund Compliance strictly from verified evidence."""
    from forex_ai.dashboard.strategy_controls import _capital_account_evidence
    from forex_ai.journal.runtime_health import read_broker_exposure_capture
    from forex_ai.mt5.contracts import AccountSnapshot
    from forex_ai.risk.fund_rules import (
        FundEvidenceUnavailable,
        evaluate_account_fund_compliance,
        load_active_fund_rulebook,
    )

    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    unavailable = {"label": "UNAVAILABLE", "reason": "ACCOUNT_EXPOSURE_EVIDENCE_UNAVAILABLE"}
    fund = {"status": "UNAVAILABLE", "reason": "FUND_ACCOUNT_EVIDENCE_UNAVAILABLE"}
    hwm_unavailable = {"status": "UNAVAILABLE", "reason": "ACCOUNT_EVIDENCE_UNAVAILABLE"}
    try:
        rule = load_active_fund_rulebook()
    except FundEvidenceUnavailable as exc:
        rule = None
        fund["reason"] = str(exc)
    else:
        if rule is None:
            fund["reason"] = "NO_ACTIVE_FUND_RULEBOOK"
    if not db_path.is_file():
        return {"portfolio": unavailable, "fund_compliance": fund, "hwm": hwm_unavailable}
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        acct, reason = _capital_account_evidence(con, now=now_dt)
        if acct is None:
            return {"portfolio": {**unavailable, "reason": reason or unavailable["reason"]},
                    "fund_compliance": fund, "hwm": hwm_unavailable}
        hwm = _read_hwm_provenance(con, acct["account_fingerprint"], acct["currency"])
        capture = read_broker_exposure_capture(con, account_fingerprint=acct["account_fingerprint"],
                                               currency=acct["currency"], now=now_dt, require_priced=True)
        if capture is None:
            return {"portfolio": unavailable, "fund_compliance": fund, "hwm": hwm}
        try:
            account = AccountSnapshot.model_validate(capture["account"])
            if account.identity_fingerprint != acct["account_fingerprint"] or account.captured_at_utc != capture["captured_at"]:
                raise ValueError("ACCOUNT_CAPTURE_MISMATCH")
        except (ValueError, KeyError, TypeError):
            return {"portfolio": unavailable, "fund_compliance": fund, "hwm": hwm}
        try:
            portfolio = _project_captured_portfolio(con, capture, account, now_dt)
        except (sqlite3.Error, ArithmeticError, ValueError, KeyError, TypeError, OSError):
            portfolio = unavailable
        if rule is not None:
            try:
                fund = evaluate_account_fund_compliance(con, rule, account=account).as_dict()
            except FundEvidenceUnavailable as exc:
                fund["reason"] = str(exc)
        return {"portfolio": portfolio, "fund_compliance": fund, "hwm": hwm}


def _read_hwm_provenance(con: sqlite3.Connection, account_fingerprint: str,
                         account_currency: str) -> dict[str, Any]:
    """Read-only provenance; a persisted checkpoint is not a lifetime-from-inception claim.

    Mirrors ``reconcile_account_hwm_in_transaction``: a legacy row without a
    currency match and checkpoint balance/equity/anchor is migration-required,
    never "verified".
    """
    try:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_hwm_state_v1'"
        ).fetchone()
        if exists is None:
            return {"status": "UNAVAILABLE", "reason": "NO_PERSISTENT_HWM_CHECKPOINT"}
        row = con.execute(
            "SELECT currency,hwm_equity,updated_at_utc,checkpoint_balance,checkpoint_equity,"
            "checkpoint_started_at_utc FROM account_hwm_state_v1 "
            "WHERE account_fingerprint=? AND program_id='lifetime'",
            (account_fingerprint,),
        ).fetchone()
    except sqlite3.Error:
        return {"status": "UNAVAILABLE", "reason": "HWM_CHECKPOINT_UNREADABLE"}
    if row is None:
        return {"status": "UNAVAILABLE", "reason": "NO_PERSISTENT_HWM_CHECKPOINT"}
    if (row["currency"] != account_currency or row["checkpoint_balance"] is None
            or row["checkpoint_equity"] is None
            or row["checkpoint_started_at_utc"] is None):
        return {"status": "UNAVAILABLE", "reason": "HWM_CHECKPOINT_MIGRATION_REQUIRED"}
    return {"status": "VERIFIED_SINCE_CHECKPOINT",
            "updated_at_utc": row["updated_at_utc"], "hwm_equity": row["hwm_equity"]}


def _project_captured_portfolio(con, capture, account, now):
    from decimal import Decimal

    from forex_ai.risk.exposure_capacity import BrokerExposure, build_capacity_evidence, union_capacity_rows
    from forex_ai.risk.broker_engine import RiskContext
    from forex_ai.risk.portfolio_projection import build_portfolio_projection

    profile = load_risk_profile()
    if profile.fingerprint != capture.get("profile_fingerprint"):
        raise ValueError("PORTFOLIO_PROFILE_MISMATCH")
    exposures = tuple(BrokerExposure(kind=e["kind"], ticket=e["ticket"], symbol=e["symbol"],
                                     side=e["side"], risk=Decimal(e["risk"]), group=e["group"])
                      for e in capture["exposures"])
    if (sum(e.kind == "position" for e in exposures) != capture["positions"]
            or sum(e.kind == "order" for e in exposures) != capture["pending_orders"]):
        raise ValueError("PORTFOLIO_INVENTORY_INCOMPLETE")
    from dataclasses import replace

    bounds = build_capacity_evidence(account=account, profile=profile, context=RiskContext(), calc_profit=None)
    evidence = replace(bounds, exposures=exposures)
    evidence.assert_current(account_fingerprint=account.identity_fingerprint, currency=account.currency, now=now)
    rows = con.execute(
        """SELECT strategy_id, broker_symbol, side, risk_amount, margin_required, basket_id,
                  correlation_group, broker_order_ticket, broker_position_ticket, state, account_currency
           FROM risk_reservations_v1 WHERE account_fingerprint=? AND state IN ('PENDING','INFLIGHT','OPEN')
             AND (state != 'PENDING' OR lease_expires_epoch_ms IS NULL OR lease_expires_epoch_ms > ?)""",
        (account.identity_fingerprint, int(now.timestamp() * 1000)),
    ).fetchall()
    if any(row["account_currency"] != account.currency for row in rows):
        raise ValueError("PORTFOLIO_RESERVATION_CURRENCY_MISMATCH")
    # State changed after capture may still add risk; never subtract broker risk
    # just because the journal no longer matches it.
    merged = union_capacity_rows(rows, evidence)
    managed, external = [], []
    for row in merged:
        risk = Decimal(str(row["risk_amount"]))
        if not risk.is_finite() or risk < 0:
            raise ValueError("PORTFOLIO_RISK_INVALID")
        item = {**row, "symbol": row.get("broker_symbol")}
        (managed if row["strategy_id"] is not None else external).append(item)
    return build_portfolio_projection(account_budget_total=evidence.total_budget,
                                      strategy_exposures=managed, external_exposures=external)


def serve(path: Path | None = None, *, transport: LocalControlTransport | None = None) -> None:
    """Serve the dashboard over the local control transport (PLAT-H03).

    Linux: Unix socket at ``path`` (default SOCKET). Windows: loopback
    TCP 127.0.0.1:<port> with a per-boot bearer token. The old
    TCPServer fallback that received a socket-path string is gone:
    the transport hands the server a real (host, port) tuple.
    """
    transport = transport or LocalControlTransport.for_dashboard()
    if path is not None and transport.kind == 'unix':
        transport = transport.with_socket_path(Path(path))
    socket_path = transport.socket_path
    if transport.kind == 'unix':
        if socket_path is None:
            raise RuntimeError("DASHBOARD_SOCKET_PATH_UNAVAILABLE")
        if socket_path.exists():
            # Never remove the socket of an already-running dashboard process.
            if transport.probe():
                raise RuntimeError("DASHBOARD_ALREADY_RUNNING")
            socket_path.unlink()
        old = os.umask(0o177)
        try:
            server = transport.make_server(Handler)
        finally:
            os.umask(old)
        os.chmod(socket_path, 0o600)
        token = None
    else:
        if transport.probe():
            raise RuntimeError("DASHBOARD_ALREADY_RUNNING")
        server = transport.make_server(Handler)
        token = issue_control_token(transport.runtime_dir)
    server.__dict__.update(control_transport=transport, control_token=token)
    collector = TickCollector(TICK_HUB)
    collector.start()
    LIVE_ACCOUNT.start()
    try:
        server.serve_forever(poll_interval=0.3)
    finally:
        LIVE_ACCOUNT.stop()
        collector.stop()
        server.server_close()
        if transport.kind == 'unix' and socket_path is not None:
            socket_path.unlink(missing_ok=True)
