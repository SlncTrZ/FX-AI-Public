"""F10 protected manual positions: account-bound original-R 0.15R trailing.

V2 (2026-12-17): no +0.5R breakeven move; from +0.8R of the immutable original
R, trail to 0.15R behind the executable side price for supported XAU/BTC
symbols, both BUY and SELL, using the shared pure helper. TP is never changed
and SL only ever tightens.
The existing close watchdog exclusively owns missing SL/TP; this manager only
modifies already-protected positions. Broker effects are never retried while
uncertain.
Updated: 2026-12-17 14:21.
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from typing import Any, Mapping

from forex_ai.execution.locking import LockAcquisitionError, dispatch_lock_path, file_lock
from forex_ai.execution.manual_close_claim import close_claim_pending
from forex_ai.execution.manual_trade_watchdog import (
    SUPPORTED_MANUAL_SYMBOLS,
    trailing_stop_target,
)
from forex_ai.execution.mt5 import build_protection_request, order_check_passed
from forex_ai.integration.adapters import (
    broker_position,
    quote_prices_valid,
    raw_tick_time_msc,
    symbol_contract,
)
from forex_ai.journal.db import session

QUOTE_MAX_AGE_MS = 5000


def _number(x: Any) -> Decimal:
    result = Decimal(str(x))
    if not result.is_finite():
        raise ValueError("nonfinite price")
    return result


def _fresh_executable_quote(
    quote: Any, *, side: int, account_fingerprint: str, now: datetime,
) -> tuple[Decimal | None, str]:
    """Return the executable side price only for a valid, non-future, fresh tick.

    MT5 raw ticks are stamped in broker server time; ``raw_tick_time_msc``
    normalizes them with the verified account-scoped offset before ageing.
    """
    if not isinstance(quote, Mapping):
        return None, "QUOTE_UNAVAILABLE"
    try:
        bid = _number(quote["bid"])
        ask = _number(quote["ask"])
        if not quote_prices_valid(bid, ask):
            return None, "QUOTE_UNAVAILABLE"
        quote_ms = raw_tick_time_msc(quote, account_fingerprint=account_fingerprint)
        if quote_ms <= 0:
            return None, "QUOTE_UNAVAILABLE"
        if now.tzinfo is None:
            return None, "QUOTE_UNAVAILABLE"
        age_ms = now.astimezone(UTC).timestamp() * 1000 - quote_ms
        if age_ms < 0 or age_ms > QUOTE_MAX_AGE_MS:
            return None, "QUOTE_STALE"
        price = bid if side == 0 else ask
        return price, "QUOTE_OK"
    except (KeyError, OverflowError, TypeError, ValueError, InvalidOperation):
        return None, "QUOTE_UNAVAILABLE"


def _identity(raw: Mapping[str, Any]) -> tuple[int, str, str, str, str]:
    return (
        int(raw["ticket"]), str(raw["symbol"]), str(raw["type"]),
        str(raw["volume"]), str(raw["price_open"]),
    )


def _protected(raw: Mapping[str, Any]) -> bool:
    try:
        return int(raw["magic"]) == 0 and _number(raw["sl"]) > 0 and _number(raw["tp"]) > 0
    except (KeyError, ValueError, TypeError, InvalidOperation):
        return False


def _create_tables(con: Any) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS manual_initial_r_v1 (
        account_fingerprint TEXT NOT NULL,
        ticket INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        side INTEGER NOT NULL,
        volume TEXT NOT NULL,
        entry TEXT NOT NULL,
        initial_sl TEXT NOT NULL,
        initial_r TEXT NOT NULL,
        PRIMARY KEY(account_fingerprint,ticket)
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS manual_sl_guard_v1 (
        account_fingerprint TEXT NOT NULL,
        ticket INTEGER NOT NULL,
        target_sl TEXT NOT NULL,
        state TEXT NOT NULL,
        started_utc TEXT NOT NULL,
        PRIMARY KEY(account_fingerprint,ticket)
    )""")


def anchor_original_r(
    db_path: Path, account_fingerprint: str, raw: Mapping[str, Any],
) -> tuple[Decimal, Decimal] | None:
    """First observed protective risk, immutable per broker account/ticket.

    If SL was already moved to the profitable side before first observation,
    the true original R is unknown and no anchor is invented.
    """
    if not account_fingerprint or not _protected(raw):
        return None
    try:
        ticket, symbol, side, volume, entry = _identity(raw)
        initial = _number(raw["sl"])
        price = _number(entry)
        qty = _number(volume)
        if ticket <= 0 or qty <= 0 or side not in {"0", "1"}:
            return None
    except (ValueError, TypeError, KeyError, InvalidOperation):
        return None
    with session(db_path) as con:
        _create_tables(con)
        con.execute("BEGIN IMMEDIATE")
        found = con.execute(
            """SELECT symbol,side,volume,entry,initial_sl,initial_r
               FROM manual_initial_r_v1 WHERE account_fingerprint=? AND ticket=?""",
            (account_fingerprint,ticket),
        ).fetchone()
        if found is not None:
            if (str(found[0]) != symbol or int(found[1]) != int(side)
                    or _number(found[2]) != qty or _number(found[3]) != price):
                return None  # Ticket reuse/identity drift; fail closed
            return _number(found[4]), _number(found[5])
        risk = price-initial if side == "0" else initial-price
        if risk <= 0:
            return None
        con.execute(
            """INSERT INTO manual_initial_r_v1
               (account_fingerprint,ticket,symbol,side,volume,entry,initial_sl,initial_r)
               VALUES (?,?,?,?,?,?,?,?)""",
            (account_fingerprint,ticket,symbol,int(side),str(qty),
             str(price),str(initial),str(risk)),
        )
    return initial,risk


def _better(side: int, candidate: Decimal, old: Decimal, step: Decimal) -> bool:
    return candidate >= old+step if side == 0 else candidate <= old-step


def _target(
    raw: Mapping[str, Any], initial_r: Decimal, executable_price: Decimal,
    price_step: Decimal,
) -> tuple[Decimal,str] | None:
    """+0.8R original-R trailing at 0.15R offset; TP and tighter-SL guards."""
    if initial_r <= 0 or price_step <= 0:
        return None
    symbol = str(raw["symbol"]).upper()
    side = int(raw["type"])
    # The terminal's exact broker symbols are not fungible with BTCUSDT or
    # synthetic instruments which can share the same first six letters.
    if symbol not in SUPPORTED_MANUAL_SYMBOLS:
        return None
    if side not in (0,1):
        return None
    entry = _number(raw["price_open"])
    current_sl = _number(raw["sl"])
    target = trailing_stop_target(
        symbol=symbol,
        side=side,
        entry=entry,
        original_r=initial_r,
        executable_price=executable_price,
        current_sl=current_sl,
        price_step=price_step,
    )
    if target is None:
        return None
    if side==0 and not (target < executable_price < _number(raw["tp"])):
        return None
    if side==1 and not (_number(raw["tp"]) < executable_price < target):
        return None
    return target, "TRAIL_0_15R"


def _read_guard(
    db_path: Path, account_fingerprint: str, ticket: int, side: int,
    current_sl: Decimal, price_step: Decimal,
) -> str:
    with session(db_path) as con:
        _create_tables(con)
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT target_sl,state FROM manual_sl_guard_v1
               WHERE account_fingerprint=? AND ticket=?""",
            (account_fingerprint,ticket),
        ).fetchone()
        if row is None:
            return "FREE"
        if row[1] != "VERIFIED":
            if (abs(current_sl-_number(row[0])) < price_step/2
                    or _better(side,current_sl,_number(row[0]),price_step)):
                con.execute(
                    """UPDATE manual_sl_guard_v1 SET state='VERIFIED'
                       WHERE account_fingerprint=? AND ticket=?""",
                    (account_fingerprint,ticket),
                )
                return "VERIFIED"
            return "RECONCILE_REQUIRED"  # Never resend unknown broker effect
        return "VERIFIED"


def _begin_guard(
    db_path: Path, account_fingerprint: str, ticket: int, target: Decimal,
    now: datetime,
) -> bool:
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT state FROM manual_sl_guard_v1 WHERE account_fingerprint=? AND ticket=?""",
            (account_fingerprint,ticket),
        ).fetchone()
        if row is not None and row[0] != "VERIFIED":
            return False
        con.execute(
            """INSERT INTO manual_sl_guard_v1
               (account_fingerprint,ticket,target_sl,state,started_utc)
               VALUES(?,?,?,?,?)
               ON CONFLICT(account_fingerprint,ticket) DO UPDATE SET
               target_sl=excluded.target_sl,state=excluded.state,
               started_utc=excluded.started_utc""",
            (account_fingerprint,ticket,str(target),"SEND_STARTED",now.astimezone(UTC).isoformat()),
        )
        return True


def _mark_ack(db_path: Path, account_fingerprint: str, ticket: int) -> None:
    with session(db_path) as con:
        con.execute(
            """UPDATE manual_sl_guard_v1 SET state='ACK'
               WHERE account_fingerprint=? AND ticket=? AND state='SEND_STARTED'""",
            (account_fingerprint,ticket),
        )


def protect_once(
    *, db_path: Path, broker: Any, raw: Mapping[str, Any],
    account_fingerprint: str, owned_tickets: set[int], owned_comments: set[str],
    clock: Any = lambda: datetime.now(UTC),
) -> str:
    """One ticket; fresh broker readback, exact preflight, no blind retry."""
    if not _protected(raw):
        return "SKIP"
    try:
        ticket,symbol,side_str,_,_ = _identity(raw)
        side=int(side_str)
        if ticket in owned_tickets or (raw.get("comment") and str(raw["comment"]) in owned_comments):
            return "STRATEGY_OWNED"
        if symbol.upper() not in SUPPORTED_MANUAL_SYMBOLS:
            return "UNSUPPORTED_SYMBOL"
        with file_lock(dispatch_lock_path(db_path,"controller"),blocking=False):
            if broker.fingerprint() != account_fingerprint:
                return "ACCOUNT_DRIFT"
            rows=broker.positions()
            matches=[p for p in rows if int(p.get("ticket",0))==ticket] if isinstance(rows,list) else []
            if len(matches)!=1 or not _protected(matches[0]) or _identity(matches[0])!=_identity(raw):
                return "POSITION_CHANGED"
            fresh=matches[0]
            if fresh.get('comment') != raw.get('comment') or fresh.get('identifier') != raw.get('identifier'):
                return 'POSITION_CHANGED'
            if close_claim_pending(db_path, ticket, fresh.get('identifier')):
                return 'RECONCILE_REQUIRED'
            from forex_ai.execution.manual_initial_protection import reconcile_initial
            if not reconcile_initial(db_path, account_fingerprint, fresh):
                return "RECONCILE_REQUIRED"
            anchored = anchor_original_r(db_path, account_fingerprint, fresh)
            if anchored is None:
                return 'ORIGINAL_R_UNVERIFIED'
            _, initial_r = anchored
            before=_number(fresh["sl"])
            info=broker.client.symbol_info(symbol)
            if not isinstance(info,dict) or int(info["trade_mode"])==0:
                return "CONTRACT_UNAVAILABLE"
            step=_number(info.get("trade_tick_size") or info["point"])
            guard=_read_guard(db_path,account_fingerprint,ticket,side,before,step)
            if guard=="RECONCILE_REQUIRED":
                return guard
            quote=broker.client.tick(symbol)
            executable,quote_state=_fresh_executable_quote(
                quote, side=side, account_fingerprint=account_fingerprint, now=clock(),
            )
            if executable is None:
                return quote_state
            target=_target(fresh,initial_r,executable,step)
            if target is None:
                return "HOLD"
            new_sl,reason=target
            types=broker.client.constants()
            bp=broker_position({**fresh,"price_current":float(executable)},
                               buy_type=int(types["POSITION_TYPE_BUY"]),
                               sell_type=int(types["POSITION_TYPE_SELL"]))
            contract=symbol_contract(info,symbol=symbol,trade_allowed=True,
                                     market_orders_allowed=True,session_open=True)
            request=build_protection_request(
                bp,stop_loss=new_sl,take_profit=_number(fresh["tp"]),
                contract=contract,constants=broker.client.execution_constants(),
            )
            if not order_check_passed(broker.client.order_check(request)):
                return "PREFLIGHT_REJECTED"
            # Revalidate account, ticket, SL/TP and quote freshness/price AFTER preflight.
            if broker.fingerprint()!=account_fingerprint:
                return "ACCOUNT_DRIFT"
            again=broker.positions()
            updated=[p for p in again if int(p.get("ticket",0))==ticket] if isinstance(again,list) else []
            if (len(updated)!=1 or not _protected(updated[0])
                    or _identity(updated[0])!=_identity(fresh)
                    or updated[0].get('identifier') != fresh.get('identifier')
                    or updated[0].get('comment') != fresh.get('comment')
                    or _number(updated[0]["sl"])!=before
                    or _number(updated[0]["tp"])!=_number(fresh["tp"])):
                return "POSITION_CHANGED"
            quote_again=broker.client.tick(symbol)
            executable_again,quote_state_again=_fresh_executable_quote(
                quote_again, side=side, account_fingerprint=account_fingerprint, now=clock(),
            )
            if executable_again is None:
                return quote_state_again
            target_again=_target(fresh,initial_r,executable_again,step)
            if target_again is None or target_again[0]!=new_sl:
                return "QUOTE_CHANGED"
            if not _begin_guard(db_path,account_fingerprint,ticket,new_sl,clock()):
                return "RECONCILE_REQUIRED"
            try:
                result=broker.client.update_protection(request)
            except Exception:
                return "UNKNOWN_MODIFY"  # broker might have processed the request
            if not isinstance(result,dict) or int(result.get("retcode",-1))!=10009:
                return "UNKNOWN_MODIFY"
            _mark_ack(db_path,account_fingerprint,ticket)
            return f"SENT:{reason}"
    except LockAcquisitionError:
        return "CONTROLLER_BUSY"
    except (ValueError,TypeError,KeyError,InvalidOperation,ArithmeticError):
        return "INVALID_POSITION"
    except Exception as exc:
        return f"READBACK_ERROR:{type(exc).__name__}"


def protect_positions(
    *, db_path: Path, broker: Any, rows: list[dict[str,Any]],
    account_fingerprint: str, owned: Any,
    clock: Any = lambda: datetime.now(UTC),
) -> tuple[str,...]:
    try:
        tickets,comments=owned()
    except Exception:
        return ("PROTECTION_OWNERSHIP_UNAVAILABLE",)
    events=[]
    for raw in rows:
        if not _protected(raw):
            continue
        result=protect_once(
            db_path=db_path,broker=broker,raw=raw,
            account_fingerprint=account_fingerprint,
            owned_tickets=tickets,owned_comments=comments,clock=clock,
        )
        if result not in ("HOLD","SKIP","UNSUPPORTED_SYMBOL"):
            events.append(f"PROTECT:{int(raw['ticket'])}:{result}")
    return tuple(events)
