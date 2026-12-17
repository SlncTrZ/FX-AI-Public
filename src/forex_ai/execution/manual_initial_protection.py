"""Attach missing manual protection under the existing controller lock.

Only a known-unsent or explicitly rejected modification can fall back to CLOSE.
An uncertain broker effect survives a restart and requires positive readback.
"""

from decimal import Decimal as D

from forex_ai import config
from forex_ai.execution.manual_close_claim import close_claim_pending
from forex_ai.execution.manual_protection_manager import (
    _fresh_executable_quote,
    _number,
    anchor_original_r,
)
from forex_ai.execution.mt5 import build_protection_request, order_check_passed
from forex_ai.integration.adapters import broker_position, symbol_contract
from forex_ai.journal.db import session

# MT5: REJECT, INVALID, INVALID_PRICE, INVALID_STOPS, TRADE_DISABLED,
# MARKET_CLOSED, FROZEN. A timeout, PLACED or unknown result is not a rejection.
_DEFINITE_REJECTIONS = frozenset({10006, 10013, 10015, 10016, 10017, 10018, 10029})


def _same(left, right):
    return all(
        left.get(k) == right.get(k)
        for k in (
            "ticket",
            "identifier",
            "symbol",
            "volume",
            "price_open",
            "type",
            "magic",
            "comment",
            "sl",
            "tp",
        )
    )


def _readback(adapter, fingerprint, raw, owned):
    positions = adapter.positions()
    if not isinstance(positions, list) or adapter.fingerprint() != fingerprint:
        return None
    ticket = int(raw["ticket"])
    matches = [p for p in positions if int(p["ticket"]) == ticket]
    tickets, comments = owned()
    if (
        len(matches) != 1
        or ticket in tickets
        or (raw.get("comment") and raw["comment"] in comments)
    ):
        return None
    return matches[0]


def _budget(profile, account):
    equity = _number(account["equity"])
    caps = []
    if profile.max_risk_per_trade_pct is not None:
        caps.append(equity * profile.max_risk_per_trade_pct / 100)
    if profile.max_risk_per_trade_amount is not None:
        caps.append(profile.max_risk_per_trade_amount)
    if equity <= 0 or not caps or min(caps) <= 0:
        raise ValueError("MANUAL_RISK_UNAVAILABLE")
    return min(caps)


def _prepare(adapter, raw, fingerprint, clock, db_path):
    from forex_ai.execution.manual_initial_levels import plan_levels

    client = adapter.client
    symbol, side = raw["symbol"], int(raw["type"])
    account, bound = adapter._validated_account()
    if bound != fingerprint:
        raise ValueError("ACCOUNT_DRIFT")
    info = client.symbol_info(symbol)
    if not info or info.get("name", symbol) != symbol or not int(info["trade_mode"]):
        raise ValueError("CONTRACT_UNAVAILABLE")
    point = _number(info["point"])
    step = _number(info.get("trade_tick_size") or point)
    distance = (
        max(_number(info["trade_stops_level"]), _number(info["trade_freeze_level"]))
        * point
    )
    entry, volume = _number(raw["price_open"]), _number(raw["volume"])
    types = client.constants()
    buy = side == int(types["POSITION_TYPE_BUY"])
    order_type = types["ORDER_TYPE_BUY" if buy else "ORDER_TYPE_SELL"]
    profile = config.load_risk_profile(symbol=symbol) if not raw["sl"] else None
    slip = point * profile.max_slippage_points if profile is not None else D(0)

    def loss_at(stop):
        exit_price = stop - slip if buy else stop + slip
        if exit_price <= 0:
            raise ValueError("INVALID_EXIT")
        profit = _number(
            client.order_calc_profit(
                order_type, symbol, float(volume), float(entry), float(exit_price)
            )
        )
        if profit >= 0:
            raise ValueError("INVALID_LOSS")
        return -profit + profile.conservative_fee_per_lot * volume

    def quote():
        tick = client.tick(symbol)
        executable, reason = _fresh_executable_quote(
            tick, side=side, account_fingerprint=fingerprint, now=clock()
        )
        if executable is None:
            raise ValueError(reason)
        return tick, executable

    tick, price = quote()
    if raw["sl"] and not raw["tp"]:
        # A trailing stop is not the original risk. When the owner only
        # removed TP, recover the original distance without moving their SL.
        sl = _number(raw["sl"])
        with session(db_path) as con:
            anchor = None
            if con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='manual_initial_r_v1'"
            ).fetchone():
                anchor = con.execute(
                    """SELECT symbol,side,volume,entry,initial_r FROM manual_initial_r_v1
                    WHERE account_fingerprint=? AND ticket=?""",
                    (fingerprint, int(raw["ticket"])),
                ).fetchone()
        if anchor is not None:
            if (anchor[0], anchor[1], _number(anchor[2]), _number(anchor[3])) != (
                symbol,
                side,
                volume,
                entry,
            ):
                raise ValueError("ORIGINAL_R_SCOPE_MISMATCH")
            risk = _number(anchor[4])
        else:
            risk = entry - sl if buy else sl - entry
        if risk <= 0:
            raise ValueError("ORIGINAL_R_UNAVAILABLE")
        tp = entry + 2 * risk if buy else entry - 2 * risk
    else:
        sl, tp = plan_levels(
            buy=buy,
            entry=entry,
            sl=_number(raw["sl"]),
            tp=_number(raw["tp"]),
            bid=_number(tick["bid"]),
            ask=_number(tick["ask"]),
            step=step,
            min_distance=distance,
            risk_per_trade=_budget(profile, account),
            loss_at=loss_at,
        )
    bp = broker_position(
        {**raw, "price_current": float(price)},
        buy_type=int(types["POSITION_TYPE_BUY"]),
        sell_type=int(types["POSITION_TYPE_SELL"]),
    )
    contract = symbol_contract(
        info,
        symbol=symbol,
        trade_allowed=True,
        market_orders_allowed=True,
        session_open=True,
    )
    request = build_protection_request(
        bp,
        stop_loss=sl,
        take_profit=tp,
        contract=contract,
        constants=client.execution_constants(),
    )
    if not order_check_passed(client.order_check(request)):
        return None
    account, bound = adapter._validated_account()
    if bound != fingerprint or (
        profile is not None and config.load_risk_profile(symbol=symbol) != profile
    ):
        raise ValueError("POLICY_OR_ACCOUNT_CHANGED")
    if not raw["sl"] and (
        (buy and sl <= slip) or loss_at(sl) > _budget(profile, account) / 2
    ):
        return None
    _, latest = quote()
    low, high = (sl, tp) if buy else (tp, sl)
    if not low < latest < high or min(latest - low, high - latest) < distance:
        return None
    return request


def reconcile_initial(db_path, fingerprint, raw):
    """Require exact broker readback before another autonomous SL/TP change."""
    key = (fingerprint, int(raw["ticket"]))
    with session(db_path) as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='manual_attach_pending_v1'"
        ).fetchone():
            return True
        pending = con.execute(
            "SELECT sl,tp FROM manual_attach_pending_v1 WHERE account_fingerprint=? AND ticket=?",
            key,
        ).fetchone()
        if pending is None:
            return True
        if _number(raw["sl"]) != _number(pending[0]) or _number(raw["tp"]) != _number(
            pending[1]
        ):
            return False
        con.execute(
            "DELETE FROM manual_attach_pending_v1 WHERE account_fingerprint=? AND ticket=? AND sl=? AND tp=?",
            (*key, *pending),
        )
        return True


def attach_missing(adapter, db_path, raw, fingerprint, owned, clock):
    """Called only after grace and eligibility. None permits the existing close preflight."""
    ticket = int(raw["ticket"])
    key = (fingerprint, ticket)
    with session(db_path) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS manual_attach_pending_v1 (
            account_fingerprint TEXT NOT NULL, ticket INTEGER NOT NULL,
            sl TEXT NOT NULL, tp TEXT NOT NULL, PRIMARY KEY(account_fingerprint,ticket))""")
        if con.execute(
            "SELECT 1 FROM manual_attach_pending_v1 WHERE account_fingerprint=? AND ticket=?",
            key,
        ).fetchone():
            return "RECONCILE_REQUIRED"
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='manual_sl_guard_v1'").fetchone():
            pending = con.execute(
                "SELECT target_sl FROM manual_sl_guard_v1 WHERE account_fingerprint=? AND ticket=? AND state!='VERIFIED'",
                key,
            ).fetchone()
            if pending is not None:
                if _number(raw['sl']) != _number(pending[0]):
                    return "RECONCILE_REQUIRED"
                con.execute("UPDATE manual_sl_guard_v1 SET state='VERIFIED' WHERE account_fingerprint=? AND ticket=?", key)
    try:
        request = _prepare(adapter, raw, fingerprint, clock, db_path)
    except (ArithmeticError, ValueError, KeyError, TypeError, OSError, RuntimeError):
        request = None
    current = _readback(adapter, fingerprint, raw, owned)
    if (
        current is None
        or not _same(raw, current)
        or close_claim_pending(db_path, ticket, raw.get("identifier"))
    ):
        return "POSITION_CHANGED"
    if request is None:
        return None
    with session(db_path) as con:
        changed = con.execute(
            "INSERT OR IGNORE INTO manual_attach_pending_v1 VALUES (?,?,?,?)",
            (*key, str(request["sl"]), str(request["tp"])),
        )
        if not changed.rowcount:
            return "RECONCILE_REQUIRED"
    try:
        if adapter.fingerprint() != fingerprint:
            with session(db_path) as con:
                con.execute(
                    "DELETE FROM manual_attach_pending_v1 WHERE account_fingerprint=? AND ticket=?",
                    key,
                )
            return "ACCOUNT_DRIFT"
        reply = adapter.client.update_protection(request)
        latest = _readback(adapter, fingerprint, raw, owned)
        if latest is None:
            return "RECONCILE_REQUIRED"
        if _same({**raw, "sl": request["sl"], "tp": request["tp"]}, latest):
            anchor_original_r(db_path, fingerprint, latest)
            outcome = "PROTECTION_VERIFIED"
        elif (
            _same(raw, latest)
            and isinstance(reply, dict)
            and reply.get("retcode") in _DEFINITE_REJECTIONS
        ):
            outcome = None
        else:
            return "RECONCILE_REQUIRED"
        with session(db_path) as con:
            con.execute(
                "DELETE FROM manual_attach_pending_v1 WHERE account_fingerprint=? AND ticket=?",
                key,
            )
        return outcome
    except Exception:  # noqa: BLE001 - an external modify may already have reached the broker
        return "RECONCILE_REQUIRED"
