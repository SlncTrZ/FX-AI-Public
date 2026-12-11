"""Owner-gated, fail-closed dashboard controls using the existing MT5/risk/journal stack."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from forex_ai.config import load_execution_enabled, load_risk_profile, load_runtime_config
from forex_ai.execution.account_mode import account_mode_label
from forex_ai.execution.locking import dispatch_lock_path, file_lock
from forex_ai.execution.readiness import broker_trade_permitted
from forex_ai.execution.auto_week import is_auto_managed_control
from forex_ai.journal.db import utc_now_parts
from forex_ai.journal.integration_repository import TradingControlState, load_trading_control
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import assert_account_matches
from forex_ai.runtime.ops import assess_runtime_health

UTC = timezone.utc
OFFLINE_RESET_CONFIRMATION = "RESET-INSTALLER-SAFETY-LOCK"
OFFLINE_RESET_REASON = "OPERATOR_OFFLINE_KILL_RESET"
OFFLINE_RESET_REASONS = frozenset({"INSTALLER_SAFE_DEFAULT"})


class ControlDenied(ValueError):
    def __init__(self, reason: str, status: int = 409):
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class ArmCheck:
    account_type: str
    ready: bool
    reasons: tuple[str, ...]


def _fresh_account() -> tuple[dict, str]:
    cfg = load_runtime_config()
    client = MT5Client(cfg)
    try:
        if not client.connect():
            raise ControlDenied("MT5_CONNECT_FAILED")
        raw = client.account_info() or {}
        assert_account_matches(raw, require_binding=True)
        if not broker_trade_permitted(raw, client.terminal_info() or {}):
            raise ControlDenied("MT5_TRADING_PERMISSION_BLOCKED")
        return raw, account_mode_label(raw)
    except ControlDenied:
        raise
    except Exception as exc:
        raise ControlDenied("MT5_ACCOUNT_VERIFICATION_FAILED") from exc
    finally:
        client.close()


def arm_preflight() -> ArmCheck:
    cfg = load_runtime_config()
    now = datetime.now(UTC)
    reasons: list[str] = []
    try:
        _, mode = _fresh_account()
    except ControlDenied as exc:
        mode = "UNKNOWN"
        reasons.append(exc.reason)
    control = load_trading_control(cfg.db_path)
    if not load_execution_enabled():
        reasons.append("EXECUTION_DISABLED")
    if control.maintenance_mode:
        reasons.append("MAINTENANCE_MODE")
    if control.kill_switch and not is_auto_managed_control(control):
        reasons.append("SAFETY_KILL_REQUIRES_OFFLINE_RESET")
    health = assess_runtime_health(cfg.db_path, now_utc=now)
    if not health.healthy:
        reasons.extend("OPS_" + r for r in health.reasons)
    risk = load_risk_profile()
    if not risk.enabled or risk.kill_switch:
        reasons.append("RISK_PROFILE_BLOCKED")
    return ArmCheck(mode, not reasons, tuple(dict.fromkeys(reasons)))


def _update_control(action: str, *, mode: str = "") -> dict:
    db = load_runtime_config().db_path
    if not db.is_file():
        raise ControlDenied("CONTROL_DATABASE_MISSING", 503)
    now = datetime.now(UTC)
    with (
        file_lock(dispatch_lock_path(db, "controller"), exclusive=True, timeout_seconds=5.0),
        sqlite3.connect(db, timeout=8, isolation_level=None) as con,
    ):
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=8000")
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT * FROM trading_control_state WHERE singleton=1").fetchone()
            old = (TradingControlState(bool(row["armed"]), datetime.fromisoformat(row["arm_expires_at_utc"]) if row["arm_expires_at_utc"] else None,
                        bool(row["kill_switch"]), bool(row["maintenance_mode"]), str(row["reason"])) if row else TradingControlState())
            if action == "arm":
                if old.maintenance_mode or (old.kill_switch and not is_auto_managed_control(old)):
                    raise ControlDenied("MANUAL_SAFETY_LOCK_ACTIVE")
                if old.allows_new_entries(now_utc=now):
                    raise ControlDenied("ALREADY_ARMED")
                # Persistent ARM on both account types; only a new owner
                # authorization converts an expired legacy lease to persistent.
                after = TradingControlState(True, None, False, False, f"OPERATOR_ARM_{mode}")
            elif action == "disarm":
                if not old.armed and not old.arm_expires_at_utc:
                    raise ControlDenied("ALREADY_DISARMED")
                after = TradingControlState(False, None, old.kill_switch, old.maintenance_mode, "OPERATOR_DISARM")
            elif action == "kill":
                if old.kill_switch and not old.armed:
                    raise ControlDenied("KILL_ALREADY_ACTIVE")
                after = TradingControlState(False, None, True, old.maintenance_mode, "OPERATOR_EMERGENCY_STOP")
            elif action == "unkill":
                if not old.kill_switch:
                    raise ControlDenied("KILL_NOT_ACTIVE")
                # UNKILL clears KILL only; always stays DISARMED and preserves maintenance/journal/baseline.
                after = TradingControlState(False, None, False, old.maintenance_mode, "OPERATOR_UNKILL")
            else:
                raise ControlDenied("INVALID_ACTION", 400)
            ts, epoch = utc_now_parts()
            con.execute(
                """INSERT INTO trading_control_state(singleton,armed,arm_expires_at_utc,kill_switch,maintenance_mode,updated_at_utc,reason)
                   VALUES (1,?,?,?,?,?,?)
                   ON CONFLICT(singleton) DO UPDATE SET armed=excluded.armed,arm_expires_at_utc=excluded.arm_expires_at_utc,
                    kill_switch=excluded.kill_switch,maintenance_mode=excluded.maintenance_mode,updated_at_utc=excluded.updated_at_utc,
                    reason=excluded.reason""",
                (int(after.armed), after.arm_expires_at_utc.isoformat() if after.arm_expires_at_utc else None,
                 int(after.kill_switch), int(after.maintenance_mode), ts, after.reason),
            )
            payload = json.dumps({
                "action": action.upper(), "account_type": mode or None,
                "before": {"armed": old.armed, "kill_switch": old.kill_switch, "reason": old.reason},
                "after": {"armed": after.armed, "kill_switch": after.kill_switch, "reason": after.reason,
                          "expires_at": after.arm_expires_at_utc.isoformat() if after.arm_expires_at_utc else None},
                "actor": "unix_socket_local_principal",
            })
            con.execute(
                """INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json)
                   VALUES(?,?,?,?,?)""", (ts, epoch, "OPERATOR_TRADING_CONTROL", "dashboard", payload),
            )
            con.commit()
        except BaseException:
            con.rollback()
            raise
    return {"action": action, "armed": after.armed, "kill_switch": after.kill_switch,
            "expires_at": after.arm_expires_at_utc.isoformat() if after.arm_expires_at_utc else None}


def reset_installer_safety_lock(*, confirmation: str, db_path=None,
                                expected_reason: str = "INSTALLER_SAFE_DEFAULT") -> dict:
    """Owner offline reset for the installer's safe-default KILL only.

    This never ARM. It refuses any manually engaged KILL/maintenance state and
    only clears the exact installer seed after an explicit confirmation phrase.
    """
    if confirmation != OFFLINE_RESET_CONFIRMATION:
        raise ControlDenied("OFFLINE_RESET_CONFIRMATION_REQUIRED", 400)
    if expected_reason not in OFFLINE_RESET_REASONS:
        raise ControlDenied("OFFLINE_RESET_REASON_UNSUPPORTED", 400)
    db = db_path if db_path is not None else load_runtime_config().db_path
    if not db.is_file():
        raise ControlDenied("CONTROL_DATABASE_MISSING", 503)
    with sqlite3.connect(db, timeout=8, isolation_level=None) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=8000")
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT * FROM trading_control_state WHERE singleton=1").fetchone()
            if row is None:
                raise ControlDenied("CONTROL_STATE_MISSING")
            armed = bool(row["armed"])
            armed_until = row["arm_expires_at_utc"]
            kill_switch = bool(row["kill_switch"])
            maintenance = bool(row["maintenance_mode"])
            reason = str(row["reason"] or "")
            if armed or armed_until:
                raise ControlDenied("OFFLINE_RESET_REQUIRES_DISARMED")
            if maintenance:
                raise ControlDenied("OFFLINE_RESET_MAINTENANCE_ACTIVE")
            if not kill_switch:
                return {"status": "ALREADY_CLEARED", "armed": False, "kill_switch": False,
                        "reason": reason, "reset": False}
            if reason != expected_reason:
                raise ControlDenied("OFFLINE_RESET_REASON_MISMATCH")
            ts, epoch = utc_now_parts()
            con.execute(
                """UPDATE trading_control_state SET armed=0,arm_expires_at_utc=NULL,
                     kill_switch=0,maintenance_mode=0,updated_at_utc=?,reason=?
                   WHERE singleton=1""",
                (ts, OFFLINE_RESET_REASON),
            )
            con.execute(
                """INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json)
                   VALUES(?,?,?,?,?)""",
                (ts, epoch, "OPERATOR_TRADING_CONTROL", "offline_reset", json.dumps({
                    "action": "OFFLINE_RESET_INSTALLER_SAFETY_LOCK",
                    "before": {"armed": armed, "kill_switch": kill_switch,
                               "maintenance_mode": maintenance, "reason": reason},
                    "after": {"armed": False, "kill_switch": False,
                              "maintenance_mode": False, "reason": OFFLINE_RESET_REASON},
                    "actor": "offline_operator_cli",
                    "armed_this_request": False,
                }, sort_keys=True)),
            )
            con.commit()
        except BaseException:
            con.rollback()
            raise
    return {"status": "RESET", "armed": False, "kill_switch": False,
            "reason": OFFLINE_RESET_REASON, "reset": True}


def _reset_session_and_baseline(request_id: str, expected_account: dict) -> dict:
    from decimal import Decimal
    from forex_ai.mt5.contracts import canonical_fingerprint
    from forex_ai.runtime.level_reset import _record
    from forex_ai.dashboard.strategy_controls import strategy_mode_lock

    cfg = load_runtime_config()
    if not cfg.db_path.is_file():
        raise ControlDenied("CONTROL_DATABASE_MISSING", 503)
    with strategy_mode_lock(exclusive=True):
        client = MT5Client(cfg)
        try:
            if not client.connect():
                raise ControlDenied("MT5_CONNECT_FAILED")
            raw = client.account_info() or {}
            assert_account_matches(raw, require_binding=True)
            identity = (int(raw["login"]), str(raw["server"]), str(raw["currency"]))
            if not identity[0] or not raw.get("server") or not raw.get("currency"):
                raise ControlDenied("MT5_ACCOUNT_IDENTITY_UNAVAILABLE")
            account_identity = dict(zip(("login", "server", "currency"), identity))
            if account_identity != expected_account:
                raise ControlDenied("EXPECTED_ACCOUNT_MISMATCH")
            fingerprint = canonical_fingerprint(dict(zip(("login", "server", "currency"), identity)))
            with sqlite3.connect(cfg.db_path, timeout=8, isolation_level=None) as con:
                con.execute("PRAGMA busy_timeout=8000")
                con.execute("BEGIN IMMEDIATE")
                try:
                    for (encoded,) in con.execute(
                        "SELECT payload_json FROM audit_events WHERE event_type='SESSION_RESET' "
                        "AND entity_id=? ORDER BY id DESC", ("account:" + fingerprint,)
                    ):
                        prior = json.loads(encoded)
                        if prior.get("request_id") == request_id:
                            return prior["result"]
                    # Do not change sizing underneath an existing approval/send.
                    # The IMMEDIATE transaction also serializes intent registration.
                    if con.execute(
                        "SELECT 1 FROM order_intents_v1 WHERE state IN "
                        "('INTENT_CREATED','RISK_APPROVED','PREFLIGHT_PASSED','SEND_STARTED','UNKNOWN') LIMIT 1"
                    ).fetchone():
                        raise ControlDenied("SESSION_RESET_EXECUTION_IN_FLIGHT")
                    positions = client.positions()
                    orders = client.active_orders()
                    if not isinstance(positions, (list, tuple)) or not isinstance(orders, (list, tuple)):
                        raise ControlDenied("MT5_EXPOSURE_VERIFICATION_FAILED")
                    if positions or orders:
                        raise ControlDenied("SESSION_RESET_REQUIRES_FLAT_ACCOUNT")
                    checked = client.account_info() or {}
                    assert_account_matches(checked, require_binding=True)
                    if (int(checked["login"]), str(checked["server"]), str(checked["currency"])) != identity:
                        raise ControlDenied("MT5_ACCOUNT_CHANGED")
                    balance = Decimal(str(checked.get("balance")))
                    equity = Decimal(str(checked.get("equity")))
                    if not balance.is_finite() or balance <= 0 or not equity.is_finite() or equity <= 0:
                        raise ControlDenied("INVALID_ACCOUNT_BALANCE", 400)
                    now = datetime.now(UTC)
                    baseline = _record(con, identity, balance, "SESSION_RESET_OPERATOR", "session_reset:" + request_id, now)
                    result = {"action": "reset_session", "base_v0": float(balance), "equity": float(equity),
                              "account_identity": account_identity,
                              "reset_at": now.isoformat(), "session_id": request_id, "request_id": request_id}
                    payload = {"account_identity_fingerprint": fingerprint, "account_currency": identity[2],
                               "session_id": request_id, "request_id": request_id,
                               "balance": str(balance), "equity": str(equity), "actor": "unix_socket_local_principal",
                               "baseline": baseline, "result": result}
                    con.execute(
                        "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) "
                        "VALUES(?,?,?,?,?,?)",
                        (now.isoformat(), int(now.timestamp()*1000), "SESSION_RESET", "dashboard",
                         "account:" + fingerprint, json.dumps(payload)),
                    )
                    con.commit()
                    return result
                except BaseException:
                    con.rollback()
                    raise
        except ControlDenied:
            raise
        except Exception as exc:
            raise ControlDenied("SESSION_RESET_VERIFICATION_FAILED") from exc
        finally:
            client.close()


def change_control(action: str, payload: dict, *, strategy_path=None, db_path=None) -> dict:
    if action not in {"arm", "disarm", "kill", "unkill", "reset_session"}:
        raise ControlDenied("INVALID_ACTION", 400)
    if not isinstance(payload, dict):
        raise ControlDenied("INVALID_PAYLOAD", 400)
    if action == "reset_session":
        if payload.get("confirmation") != "RESET SESSION":
            raise ControlDenied("CONFIRM_RESET_SESSION", 400)
        from uuid import UUID
        request_id = payload.get("request_id")
        try:
            if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
                raise ValueError("noncanonical UUID")
        except (ValueError, AttributeError):
            raise ControlDenied("INVALID_RESET_REQUEST_ID", 400) from None
        expected_account = payload.get("expected_account")
        if (not isinstance(expected_account, dict)
                or set(expected_account) != {"login", "server", "currency"}
                or type(expected_account.get("login")) is not int
                or expected_account["login"] <= 0
                or not isinstance(expected_account.get("server"), str)
                or not expected_account["server"]
                or not isinstance(expected_account.get("currency"), str)
                or not expected_account["currency"]):
            raise ControlDenied("INVALID_EXPECTED_ACCOUNT", 400)
        return _reset_session_and_baseline(request_id, expected_account)
    if action == "arm":
        from forex_ai.dashboard.owner_controls import revision_atomic_arm

        def persist(_action, _payload):
            check = arm_preflight()
            if not check.ready:
                raise ControlDenied("PREFLIGHT:" + ",".join(check.reasons))
            if payload.get("confirmation") != "ARM":
                raise ControlDenied("CONFIRM_ARM", 400)
            return _update_control("arm", mode=check.account_type)

        return revision_atomic_arm(payload, executor=persist, path=strategy_path,
                                   db_path=db_path or load_runtime_config().db_path)
    confirmations = {"disarm": "DISARM", "kill": "EMERGENCY STOP", "unkill": "CLEAR KILL"}
    confirmation = confirmations[action]
    if payload.get("confirmation") != confirmation:
        raise ControlDenied("CONFIRM_" + action.upper(), 400)
    return _update_control(action)
