"""Switch MT5 account and cleanly reset runtime journal.

Updated: 2026-12-04 08:41
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from forex_ai.config import load_runtime_config
from forex_ai.dashboard.control import arm_preflight, change_control
from forex_ai.dashboard.strategy_controls import read_strategy_controls
from forex_ai.journal.db import initialize, read_session
from forex_ai.journal.integration_repository import (
    TradingControlState,
    save_trading_control,
)
from forex_ai.mt5.symbols import (
    canonical_instrument,
    parse_account_symbol_map,
    resolve_symbol_strict,
)
from forex_ai.risk.account_guard import (
    DEFAULT_FINGERPRINT_PATH,
    account_matches,
    bind_account,
)
from forex_ai.strategy.config import load_strategy_snapshot

_ACCOUNT_FIELDS = ("login", "server", "currency")
_FIRST_TO_RESTORE = ("forex-ai-dashboard.service", "forex-ai-observe.service")


def _account_key(account: dict[str, Any]) -> tuple[int, str, str]:
    return int(account["login"]), str(account["server"]).strip(), str(account["currency"]).strip().upper()


def _updated_symbol_map(mt5: Any, account: dict[str, Any], configured: tuple[str, ...],
                        env_lines: list[str]) -> str:
    rows = mt5.symbols_get()
    if not rows:
        raise RuntimeError("MT5_SYMBOL_INVENTORY_UNAVAILABLE")
    names = {row.name for row in rows}
    current = [line.partition("=")[2].strip() for line in env_lines
               if line.partition("=")[0].strip() == "FOREX_AI_SYMBOL_MAP"]
    if len(current) > 1:
        raise RuntimeError("MT5_SYMBOL_MAP_DUPLICATED")
    value = current[0] if current else os.getenv("FOREX_AI_SYMBOL_MAP", "[]")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    entries = parse_account_symbol_map(value)
    key = _account_key(account)
    prior = next((entry for entry in entries if _account_key(entry) == key), None)
    mapping = dict(prior["symbols"]) if prior else {}
    required = {canonical_instrument(symbol) or symbol for symbol in configured}
    for base in sorted(required | {"XAUUSD", "EURUSD", "BTCUSD"} | mapping.keys()):
        candidates = {name for name in names if name == base or canonical_instrument(name) == base}
        actual = mapping.get(base)
        if actual is not None:
            if actual not in candidates:
                raise RuntimeError(f"MT5_SYMBOL_MAPPING_UNRESOLVED:{base}")
        elif candidates or base in required:
            actual = resolve_symbol_strict(base, [{"name": name} for name in candidates])
            if actual is None:
                raise RuntimeError(f"MT5_SYMBOL_MAPPING_UNRESOLVED:{base}")
            mapping[base] = actual
    updated = dict(zip(_ACCOUNT_FIELDS, key, strict=True), symbols=mapping)
    merged = [entry if _account_key(entry) != key else updated for entry in entries]
    if prior is None:
        merged.append(updated)
    # Write a single-quoted systemd EnvironmentFile value, without literal apostrophes.
    return "'" + json.dumps(merged).replace("'", r"\u0027") + "'"


def _require_terminal_info(mt5: Any) -> Any:
    """Return MT5 terminal_info, failing closed instead of dereferencing None."""
    info = mt5.terminal_info()
    if info is None:
        raise RuntimeError("MT5_TERMINAL_INFO_UNAVAILABLE")
    return info


def _require_flat_account(mt5: Any) -> None:
    for label, getter in (("POSITIONS", mt5.positions_get), ("ORDERS", mt5.orders_get)):
        result = getter()
        if result is None:
            raise RuntimeError(f"MT5_{label}_UNAVAILABLE")
        if len(result):
            raise RuntimeError(f"ACCOUNT_HAS_OPEN_{label}:{len(result)}")


def _stop_background_units() -> tuple[str, ...]:
    try:
        units_raw = subprocess.check_output([
            "systemctl", "--user", "list-units", "forex-ai*", "--all", "--type=service,timer", "--output=json",
        ], text=True)
        units = json.loads(units_raw)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"SYSTEMD_LIST_UNITS_FAILED:{exc.returncode}") from exc
    except ValueError as exc:
        raise RuntimeError("SYSTEMD_LIST_UNITS_INVALID") from exc
    restore = tuple(u["unit"] for u in units if u["active"] in ("active", "reloading"))
    names = [u["unit"] for u in units if u["active"] not in ("inactive", "failed")]
    if names:
        try:
            subprocess.run(["systemctl", "--user", "stop", *names], check=True)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"SYSTEMD_STOP_UNITS_FAILED:{exc.returncode}") from exc
    return restore


def _reset_control(db_path: Path) -> TradingControlState:
    if not db_path.exists():
        return TradingControlState()
    with read_session(db_path) as con:
        row = con.execute("SELECT kill_switch, maintenance_mode, reason FROM trading_control_state WHERE singleton=1").fetchone()
    if row is None:
        return TradingControlState()
    kill, maintenance, reason = row
    return TradingControlState(kill_switch=bool(kill), maintenance_mode=bool(maintenance),
                               reason=reason if kill or maintenance else "ACCOUNT_SWITCH_RESET")


def _restore_units(units: tuple[str, ...]) -> None:
    for group in (tuple(unit for unit in _FIRST_TO_RESTORE if unit in units),
                  tuple(unit for unit in units if unit not in _FIRST_TO_RESTORE)):
        if group:
            subprocess.run(["systemctl", "--user", "start", *group], check=True)


def switch_account(*, arm: bool = False, host: str = "127.0.0.1", port: int = 18812) -> dict[str, Any]:
    import rpyc

    cfg = load_runtime_config()
    db_path = Path(cfg.db_path)
    config_dir = Path(os.environ.get("FOREX_AI_CONFIG_DIR") or DEFAULT_FINGERPRINT_PATH.parent).expanduser()
    env_file = config_dir / "execution.env"
    original_env = env_file.read_bytes()
    env_lines = original_env.decode("utf-8").splitlines()

    print("--- 1. Connecting to MT5 Terminal via RPyC ---")
    with closing(rpyc.classic.connect(host, port)) as c:
        c._config["sync_request_timeout"] = 30
        mt5 = c.modules.MetaTrader5
        if not mt5.initialize():
            raise RuntimeError("MT5_INITIALIZE_FAILED")
        a = mt5.account_info()
        if a is None:
            raise RuntimeError("MT5_ACCOUNT_INFO_UNAVAILABLE")
        account = {field: getattr(a, field) for field in _ACCOUNT_FIELDS}
        key = _account_key(account)
        login, server, currency = key
        if login <= 0 or not server or not currency or any(char in server for char in ('\r', '\n', '\x00')):
            raise RuntimeError("MT5_ACCOUNT_IDENTITY_INVALID")
        _require_flat_account(mt5)
        terminal = _require_terminal_info(mt5)
        if arm and not terminal.trade_allowed:
            raise RuntimeError("MT5_ALGO_TRADING_DISABLED")
        symbol_map = _updated_symbol_map(mt5, account, cfg.symbols, env_lines)

        print("--- 2. Stopping background units ---")
        restore = _stop_background_units()
        current = mt5.account_info()
        if current is None or _account_key({field: getattr(current, field) for field in _ACCOUNT_FIELDS}) != key:
            raise RuntimeError("MT5_ACCOUNT_CHANGED_OR_UNAVAILABLE")
        _require_flat_account(mt5)
        balance, equity = float(current.balance), float(current.equity)

    control = _reset_control(db_path)
    if env_file.read_bytes() != original_env:
        raise RuntimeError("EXECUTION_ENV_CHANGED_DURING_RESET")
    print("--- 3. Updating execution.env ---")
    replacements = {"MT5_LOGIN": str(login), "MT5_SERVER": server, "FOREX_AI_SYMBOL_MAP": symbol_map}
    new_lines = []
    for line in env_lines:
        key = line.partition("=")[0].strip()
        new_lines.append(f"{key}={replacements[key]}" if key in replacements else line)
    seen = {line.partition("=")[0].strip() for line in env_lines if "=" in line}
    new_lines.extend(f"{key}={value}" for key, value in replacements.items() if key not in seen)
    env_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    env_file.chmod(0o600)

    print("--- 4. Resetting SQLite Database ---")
    for p in (db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm"), Path(str(db_path) + "-journal")):
        p.unlink(missing_ok=True)
    initialize(db_path)
    print(f"Initialized fresh database at {db_path}")

    save_trading_control(db_path, control)

    print("--- 5. Binding New Account Fingerprint ---")
    identity = {
        "login": login,
        "server": server,
        "currency": currency,
        "balance": balance,
        "equity": equity,
    }
    fp_path = DEFAULT_FINGERPRINT_PATH
    fp = bind_account(identity, path=fp_path, confirm_overwrite=True, audit_db_path=db_path)
    if not account_matches(identity, path=fp_path):
        raise RuntimeError("ACCOUNT_BINDING_VERIFICATION_FAILED")
    print("Account binding verified.")

    print("--- 6. Restoring previously active units ---")
    _restore_units(restore)
    arm_result = None
    if arm:
        if control.kill_switch or control.maintenance_mode:
            raise RuntimeError("ACCOUNT_SWITCH_ARM_BLOCKED_BY_PRESERVED_CONTROL")
        print("--- 7. Performing ARM ---")
        revision = load_strategy_snapshot().fingerprint
        for attempt in range(61):
            state = read_strategy_controls(db_path=db_path)
            if state.get("revision") != revision:
                raise RuntimeError("STRATEGY_REVISION_CONFLICT")
            if state.get("applied") and state.get("compatible"):
                break
            if attempt == 60:
                raise RuntimeError("STRATEGY_CONFIG_PENDING_OR_INCOMPATIBLE_WORKER_ACK")
            time.sleep(1)

        check = arm_preflight()
        if not check.ready:
            print("Observer still initializing, waiting 5s...")
            time.sleep(5)
            check = arm_preflight()

        if not check.ready:
            raise RuntimeError(f"ARM_PREFLIGHT_FAILED:{check.reasons}")

        arm_result = change_control("arm", {"confirmation": "ARM", "revision": revision}, db_path=db_path)
        print(f"ARM successful: {arm_result}")

    return {
        "login": login,
        "server": server,
        "currency": currency,
        "balance": balance,
        "equity": equity,
        "fingerprint": fp,
        "armed": bool(arm_result.get("armed")) if arm_result else False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Switch MT5 account and reset runtime DB.")
    parser.add_argument("--arm", action="store_true", help="ARM after the reset (requires owner authorization).")
    parser.add_argument("--no-arm", action="store_true", help="Deprecated no-op: not ARMing is now the default.")
    args = parser.parse_args()
    if args.no_arm:
        print("WARNING: --no-arm is deprecated and ignored; the script no longer ARMs by default.")
    res = switch_account(arm=bool(args.arm) and not args.no_arm)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
