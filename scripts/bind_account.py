#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys

from forex_ai.config import load_runtime_config
from forex_ai.dashboard.error_messages import describe_error
from forex_ai.mt5.broker_clock import probe_and_sync_broker_clock
from forex_ai.mt5.client import MT5Client
from forex_ai.mt5.account_symbols import list_symbol_candidates, save_account_symbol_mapping
from forex_ai.risk.account_guard import DEFAULT_FINGERPRINT_PATH, account_fingerprint, bind_account


def _parse_symbol_map_args(items: list[str] | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw in items or []:
        if "=" not in raw:
            raise ValueError("INVALID_SYMBOL_MAP_ARG")
        base, actual = raw.split("=", 1)
        base, actual = base.strip(), actual.strip()
        if not base or not actual:
            raise ValueError("INVALID_SYMBOL_MAP_ARG")
        mapping[base] = actual
    return mapping


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Preview or explicitly bind the currently connected MT5 account identity."
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Persist the current account fingerprint. Without this flag the command is read-only.",
    )
    parser.add_argument("--expected-fingerprint", help="Exact fingerprint returned by the reviewed preview.")
    parser.add_argument(
        "--symbol-map",
        action="append",
        default=[],
        help="Explicit BASE=BROKER_SYMBOL selection for ambiguous broker contracts (e.g. XAUUSD=XAUUSD247m).",
    )
    args = parser.parse_args()
    if args.confirm and not args.expected_fingerprint:
        parser.error("--confirm requires --expected-fingerprint from preview")
    if args.expected_fingerprint is not None:
        import re
        if re.fullmatch(r"[0-9a-f]{64}", args.expected_fingerprint) is None:
            parser.error("expected fingerprint must be exactly 64 lowercase hexadecimal characters")
    try:
        explicit_map = _parse_symbol_map_args(args.symbol_map)
    except ValueError:
        parser.error("INVALID_SYMBOL_MAP_ARG: Dùng định dạng MÃ_GỐC=MÃ_BROKER.")

    cfg = load_runtime_config()
    client = MT5Client(cfg)
    if not client.connect():
        print(json.dumps({"status": "mt5_initialize_failed"}))
        print(describe_error("MT5_CONNECT_FAILED"), file=sys.stderr)
        return 2
    try:
        account = client.account_info()
        if not account:
            print(json.dumps({"status": "account_unavailable"}))
            print(describe_error("MT5_ACCOUNT_UNAVAILABLE"), file=sys.stderr)
            return 3
        fingerprint = account_fingerprint(account)
        cfg_symbols = tuple(getattr(cfg, "symbols", ()) or ())
        available = client.symbol_candidates(tuple(dict.fromkeys((*cfg_symbols, "BTCUSD", "EURUSD")))) if hasattr(client, "symbol_candidates") else []
        ambiguous = {
            base: cands
            for base in cfg_symbols
            if len(cands := list_symbol_candidates(base, available)) > 1
        }
        if not args.confirm:
            print(json.dumps({
                "status": "preview",
                "fingerprint": fingerprint,
                "persisted": False,
                "identity": {key: account.get(key) for key in ("login", "server", "currency")},
                "ambiguous_symbols": ambiguous,
                "instruction": "Verify identity in MT5; re-run with --confirm --expected-fingerprint <preview fingerprint> (add --symbol-map BASE=BROKER if ambiguous_symbols is non-empty).",
            }))
            return 0
        import hmac
        if not hmac.compare_digest(fingerprint, args.expected_fingerprint):
            print(json.dumps({"status": "account_changed", "persisted": False}))
            print(describe_error("MT5_ACCOUNT_CHANGED"), file=sys.stderr)
            return 4
        # Operator already confirmed twice on the CLI (--confirm plus the
        # previewed --expected-fingerprint); that is the explicit overwrite
        # confirmation bind_account requires. Path is the live default
        # fingerprint file on purpose: this script IS the provisioning tool.
        persisted = bind_account(
            account,
            path=DEFAULT_FINGERPRINT_PATH,
            confirm_overwrite=True,
            audit_db_path=getattr(cfg, "db_path", None),
        )
        if explicit_map:
            avail_names = {str(item.get("name") or "") for item in available}
            missing_targets = {k: v for k, v in explicit_map.items() if v not in avail_names}
            if missing_targets:
                print(json.dumps({"status": "symbol_not_found_on_broker", "missing": missing_targets, "persisted": True}))
                print("Đã liên kết tài khoản, nhưng chưa lưu ánh xạ vì không tìm thấy mã tại sàn.", file=sys.stderr)
                return 5
            save_account_symbol_mapping(account, explicit_map)
        probe_syms = tuple(dict.fromkeys(
            list(explicit_map.values())
            + [str(item["name"]) for item in available if item.get("name")][:4]
        ))
        clock_payload = None
        if probe_syms and hasattr(client, "tick"):
            clock_state = probe_and_sync_broker_clock(
                client.tick,
                symbols=probe_syms,
                account_fingerprint=persisted,
                server=str(account.get("server") or ""),
            )
            clock_payload = {
                "status": clock_state.status,
                "offset_seconds": clock_state.offset_seconds,
                "sample_count": clock_state.sample_count,
                "reason": clock_state.reason,
            }
        print(json.dumps({
            "status": "bound",
            "fingerprint": persisted,
            "persisted": True,
            "symbol_mapping": explicit_map,
            "ambiguous_symbols": ambiguous,
            "broker_clock": clock_payload,
        }))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
