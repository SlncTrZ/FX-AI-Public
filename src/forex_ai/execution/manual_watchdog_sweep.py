"""Manual trade watchdog sweep (F10) — wire the pure watchdog planner to live broker state.

Integration point: ``scripts/execute_pending.py`` (execution worker, systemd
timer 15s) runs this sweep once per healthy broker sync, BEFORE the entry
admission gates. Rationale:

* The observer loop is read-only by design and must stay that way; the D3
  observation worker never imports broker execution. The execution worker is
  the only existing loop that already holds a healthy broker sync AND a live
  MT5Client, so the sweep reuses that sync instead of opening a second broker
  connection.
* Protection must not depend on new-entry admission: the ACTUAL_FILL_RISK
  gate governs entries, never protective closes/modifies of manual positions.
  The sweep therefore runs before ``execution_blockers`` and never touches
  the intent lifecycle (no intent is created for a manual position, so the
  fill-risk gate cannot be weakened by this path — it is simply not on it).
* Only positions that are provably manual are acted on: MT5 magic == 0 AND
  no live FX-AI intent owns the ticket/comment. Any nonzero magic (including
  the FX-AI magic 260904) or any intent match marks the position
  strategy-owned and it is skipped untouched.

Effective latency (honest): the execution worker runs every 15s, so a manual
position is FIRST SEEN at most ~15s after it opens (plus sync time), and an
unprotected position is closed on the NEXT sweep, i.e. ~15-30s after it
opens. The 0.5s policy grace is enforced as 0.5s since FIRST DETECTION
(durable ``first_seen_at_utc`` below), NOT since broker open time: MT5
position ``time`` is server time (GMT+2/+3), not UTC, so broker open time
cannot be trusted for a sub-second age, and no existing loop polls faster
than 5s anyway. A dedicated sub-second poller daemon was considered and
rejected for W2: it would need a new long-running service, a second broker
connection and send-lock coordination with the lifecycle; revisit only if
the Owner asks for sub-15s enforcement.

V2 (2026-12-17): protected manual positions trail at 0.15R of the immutable
original R from +0.8R (no +0.5R breakeven); the original R is persisted per
account/ticket in ``manual_initial_r_v1`` so a moved stop is never mistaken
for original R. Missing-protection closes remain delegated to the dedicated
watchdog when ``allow_unprotected_close=False``.

Fail-closed: any broker/DB error aborts the sweep (or skips that ticket)
with an audit event; nothing is sent on uncertain state. Sends go through
the same request builders + order_check as the entry path, and CLOSE requests
carry watchdog magic 0 / comment ``WATCHDOG:close:<ticket>`` so the closing
deal is attributed manual, never FX-AI.

Updated: 2026-12-17 14:21.
"""
from __future__ import annotations

import json
import os
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from forex_ai.execution.manual_protection_manager import anchor_original_r
from forex_ai.execution.manual_trade_watchdog import (
    ACTION_CLOSE_MARKET,
    ACTION_HOLD,
    ACTION_MOVE_STOP,
    WatchdogPosition,
    collect_watchdog_actions,
)
from forex_ai.execution.mt5 import (
    MT5MarketRequestPolicy,
    MT5RequestError,
    build_close_request,
    build_protection_request,
    intent_comment,
    order_check_passed,
)
from forex_ai.execution.state import ExecutionState
from forex_ai.integration.adapters import broker_position
from forex_ai.journal.db import log_audit_event, session
from forex_ai.mt5.contracts import SymbolContract, TickSnapshot

# CLOSE requests for manual positions must NOT carry the FX-AI magic: the
# closing deal is attributed manual (magic 0, comment WATCHDOG:close:<ticket>).
WATCHDOG_CLOSE_POLICY = MT5MarketRequestPolicy(
    deviation_points=20, magic=0, comment_prefix="WATCHDOG"
)


def default_fxai_magic() -> int:
    """FX-AI magic, mirroring ``scripts/execute_pending._policy``."""
    return int(os.getenv("FOREX_AI_MAGIC", "260904"))


class ManualWatchdogSweepError(RuntimeError):
    """Infrastructure failure: sweep aborted, nothing sent."""


class WatchdogBroker(Protocol):
    """Minimal broker seam: order_check + close/modify. MT5Client satisfies it."""

    def order_check(self, request: dict[str, Any]) -> dict[str, Any] | None: ...

    def close_position(self, request: dict[str, Any]) -> dict[str, Any] | None: ...

    def update_protection(self, request: dict[str, Any]) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class SweepTicketOutcome:
    ticket: int
    action: str
    reason: str
    sent: bool = False


@dataclass(frozen=True)
class SweepResult:
    scanned: int
    manual: int
    acted: tuple[SweepTicketOutcome, ...] = ()
    held: tuple[SweepTicketOutcome, ...] = ()
    skipped: tuple[SweepTicketOutcome, ...] = ()
    failed: tuple[SweepTicketOutcome, ...] = ()


def ensure_manual_watchdog_schema(db_path: Path) -> None:
    """Durable first-seen state. Survives worker restarts by design."""
    with session(db_path) as con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS manual_watchdog_state_v2 (
                account_fingerprint TEXT NOT NULL,
                ticket INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                first_seen_at_utc TEXT NOT NULL,
                last_seen_at_utc TEXT NOT NULL,
                last_action TEXT NOT NULL DEFAULT 'HOLD',
                last_action_at_utc TEXT,
                last_reason TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(account_fingerprint, ticket)
            )"""
        )


def load_owned_position_identity(
    db_path: Path, *, account_fingerprint: str | Collection[str] | None = None,
) -> tuple[set[int], set[str]]:
    """Return owned tickets/comments for this bound account.

    Proven foreign-account intents must not shadow a manual ticket on the
    current account. Unattributed legacy intents are retained conservatively
    as owned: never close a potentially FX-AI-managed position by guessing.
    """
    if account_fingerprint is None:
        expected_fps: set[str] = set()
    elif isinstance(account_fingerprint, str):
        expected_fps = {account_fingerprint} if account_fingerprint else set()
    else:
        expected_fps = {str(x) for x in account_fingerprint if x}
    with session(db_path) as con:
        rows = con.execute(
            """SELECT i.intent_id, i.broker_position_ticket, i.state,
                ec.account_fingerprint AS claimed_account,
                el.account_fingerprint AS lifecycle_account,
                er.account_fingerprint AS reserved_account,
                cp.account_fingerprint AS provenance_account
               FROM order_intents_v1 i
               LEFT JOIN execution_claims_v1 ec ON ec.intent_id=i.intent_id
               LEFT JOIN execution_lifecycle_v1 el ON el.intent_id=i.intent_id
               LEFT JOIN execution_risk_reservations_v1 er ON er.intent_id=i.intent_id
               LEFT JOIN candidate_provenance_v1 cp ON cp.candidate_id=i.candidate_id"""
        ).fetchall()
    tickets: set[int] = set()
    comments: set[str] = set()
    terminal = {
        ExecutionState.REJECTED.value,
        ExecutionState.CANCELLED.value,
        ExecutionState.CLOSED.value,
    }
    for row in rows:
        proved_accounts = {
            str(row[k]) for k in (
                "claimed_account", "lifecycle_account",
                "reserved_account", "provenance_account",
            ) if row[k]
        }
        if expected_fps and len(proved_accounts) == 1 and proved_accounts.isdisjoint(expected_fps):
            continue  # Proven foreign account; never misidentify its ticket.
        # A conflict or unscoped legacy record still blocks manual takeover.
        if row["broker_position_ticket"] is not None:
            tickets.add(int(row["broker_position_ticket"]))
        if str(row["state"]) not in terminal:
            comments.add(intent_comment(str(row["intent_id"])))
    return tickets, comments


def _send_accepted(result: dict[str, Any] | None, constants: Mapping[str, int]) -> bool:
    if not isinstance(result, dict):
        return False
    try:
        return int(result.get("retcode", -1)) == int(constants.get("TRADE_RETCODE_DONE", 10009))
    except (TypeError, ValueError):
        return False


def _raw_to_watchdog(
    raw: Mapping[str, Any],
    *,
    first_seen_at_utc: datetime,
    strategy_owned: bool,
    buy_type: int,
    sell_type: int,
) -> WatchdogPosition:
    position_type = int(raw["type"])
    if position_type == buy_type:
        side = "BUY"
    elif position_type == sell_type:
        side = "SELL"
    else:
        raise ValueError(f"unsupported MT5 position type {position_type}")
    sl = float(raw.get("sl") or 0.0)
    tp = float(raw.get("tp") or 0.0)
    return WatchdogPosition(
        ticket=str(int(raw["ticket"])),
        symbol=str(raw["symbol"]),
        side=side,
        entry=float(raw["price_open"]),
        stop_loss=sl if sl > 0 else None,
        take_profit=tp if tp > 0 else None,
        opened_at_utc=first_seen_at_utc,
        price=float(raw["price_current"]),
        strategy_owned=strategy_owned,
    )


def run_manual_watchdog_sweep(
    *,
    db_path: Path,
    broker: WatchdogBroker,
    raw_positions: Iterable[Mapping[str, Any]],
    ticks: Mapping[str, TickSnapshot],
    contracts: Mapping[str, SymbolContract],
    constants: Mapping[str, int],
    now_utc: datetime,
    fxai_magic: int | None = None,
    allow_unprotected_close: bool = True,
    sweep_symbol: str | None = None,
    account_fingerprint: str | Collection[str] | None = None,
    position_type_buy: int = 0,
    position_type_sell: int = 1,
) -> SweepResult:
    """One protective sweep over the broker position list from a healthy sync.

    Raises ManualWatchdogSweepError (nothing sent) when ownership cannot be
    proven or the state DB is unavailable. Per-ticket send failures are
    collected in ``result.failed`` and never abort the remaining tickets.
    """
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    fxai_magic = default_fxai_magic() if fxai_magic is None else fxai_magic
    now_iso = now_utc.astimezone(UTC).isoformat()
    fingerprints = [account_fingerprint] if isinstance(account_fingerprint, str) else account_fingerprint or ()
    account_key = json.dumps(sorted(set(fingerprints)))
    try:
        ensure_manual_watchdog_schema(db_path)
        owned_tickets, owned_comments = load_owned_position_identity(
            db_path, account_fingerprint=account_fingerprint,
        )
    except Exception as exc:
        raise ManualWatchdogSweepError(
            f"MANUAL_WATCHDOG_INFRA_UNAVAILABLE:{type(exc).__name__}"
        ) from exc

    try:
        with session(db_path) as con:
            first_seen = {
                int(row["ticket"]): str(row["first_seen_at_utc"])
                for row in con.execute(
                    "SELECT ticket,first_seen_at_utc FROM manual_watchdog_state_v2 WHERE account_fingerprint=? AND active=1",
                    (account_key,),
                ).fetchall()
            }
    except Exception as exc:
        raise ManualWatchdogSweepError(
            f"MANUAL_WATCHDOG_STATE_UNAVAILABLE:{type(exc).__name__}"
        ) from exc

    scanned = 0
    manual_count = 0
    skipped: list[SweepTicketOutcome] = []
    pre_held: list[SweepTicketOutcome] = []
    pre_state_updates: dict[int, tuple[str, str]] = {}
    manual_positions: list[WatchdogPosition] = []
    by_ticket: dict[int, Mapping[str, Any]] = {}
    seen_tickets: set[int] = set()
    for raw in raw_positions or ():
        scanned += 1
        try:
            ticket = int(raw["ticket"])
            if ticket <= 0:
                raise ValueError("ticket must be > 0")
            magic = raw.get("magic")
            comment = str(raw.get("comment") or "")
        except (KeyError, TypeError, ValueError):
            skipped.append(SweepTicketOutcome(-1, "SKIP", "MANUAL_POSITION_UNPARSEABLE"))
            continue
        seen_tickets.add(ticket)
        if sweep_symbol is not None and raw.get('symbol') != sweep_symbol:
            continue
        # Manual <=> magic 0 AND no live FX-AI intent owns it. Any other
        # magic (FX-AI 260904, another EA) or any intent match => owned.
        try:
            magic = int(magic)
        except (TypeError, ValueError, OverflowError):
            skipped.append(SweepTicketOutcome(ticket, "SKIP", "MANUAL_UNKNOWN_MAGIC"))
            continue
        if magic == fxai_magic:
            skipped.append(SweepTicketOutcome(ticket, "SKIP", "MANUAL_FXAI_MAGIC"))
            continue
        if magic != 0:
            skipped.append(SweepTicketOutcome(ticket, "SKIP", "MANUAL_UNKNOWN_MAGIC"))
            continue
        if ticket in owned_tickets or (comment and comment in owned_comments):
            skipped.append(SweepTicketOutcome(ticket, "SKIP", "MANUAL_STRATEGY_OWNED"))
            continue
        if not allow_unprotected_close and (not raw.get("sl") or not raw.get("tp")):
            skipped.append(SweepTicketOutcome(ticket, "SKIP", "MANUAL_CLOSE_OWNED_BY_NEW_WORKER"))
            continue
        first_seen_iso = first_seen.get(ticket)
        if first_seen_iso is None:
            first_seen_iso = now_iso
            try:
                with session(db_path) as con:
                    con.execute(
                        """INSERT OR REPLACE INTO manual_watchdog_state_v2(
                            account_fingerprint,ticket,symbol,first_seen_at_utc,last_seen_at_utc,
                            last_action,last_reason,active
                        ) VALUES(?,?,?,?,?,?,?,1)""",
                        (account_key, ticket, str(raw.get("symbol") or ""), now_iso, now_iso, "HOLD", "MANUAL_FIRST_SEEN"),
                    )
            except Exception as exc:
                raise ManualWatchdogSweepError(
                    f"MANUAL_WATCHDOG_STATE_UNAVAILABLE:{type(exc).__name__}"
                ) from exc
        try:
            position = _raw_to_watchdog(
                raw,
                first_seen_at_utc=datetime.fromisoformat(first_seen_iso),
                strategy_owned=False,
                buy_type=position_type_buy,
                sell_type=position_type_sell,
            )
            if position.stop_loss is not None and position.take_profit is not None:
                try:
                    anchored = anchor_original_r(db_path, account_key, raw)
                except Exception as exc:
                    raise ManualWatchdogSweepError(
                        f"MANUAL_WATCHDOG_STATE_UNAVAILABLE:{type(exc).__name__}"
                    ) from exc
                if anchored is None:
                    manual_count += 1
                    pre_held.append(
                        SweepTicketOutcome(ticket, "HOLD", "MANUAL_ORIGINAL_R_UNVERIFIED")
                    )
                    pre_state_updates[ticket] = ("HOLD", "MANUAL_ORIGINAL_R_UNVERIFIED")
                    continue
                position = replace(position, original_r=float(anchored[1]))
            contract = contracts.get(position.symbol)
            if contract is not None:
                step_value = contract.trade_tick_size or contract.point
                if step_value is not None and float(step_value) > 0:
                    position = replace(position, price_step=float(step_value))
            manual_count += 1
            manual_positions.append(position)
            by_ticket[ticket] = raw
        except (KeyError, TypeError, ValueError):
            skipped.append(SweepTicketOutcome(ticket, "SKIP", "MANUAL_POSITION_UNPARSEABLE"))

    planned = collect_watchdog_actions(manual_positions, now_utc=now_utc)
    acted: list[SweepTicketOutcome] = []
    held: list[SweepTicketOutcome] = list(pre_held)
    failed: list[SweepTicketOutcome] = []
    state_updates: dict[int, tuple[str, str]] = dict(pre_state_updates)
    for position, action in planned:
        ticket = int(position.ticket)
        raw = by_ticket[ticket]
        if action.action == ACTION_HOLD:
            held.append(SweepTicketOutcome(ticket, "HOLD", action.reason))
            state_updates[ticket] = ("HOLD", action.reason)
            continue
        event_type = "MANUAL_WATCHDOG_CLOSE" if action.action == ACTION_CLOSE_MARKET else "MANUAL_WATCHDOG_MOVE_STOP"
        try:
            broker_position_value = broker_position(
                raw, buy_type=position_type_buy, sell_type=position_type_sell
            )
            contract = contracts.get(position.symbol)
            if contract is None:
                raise MT5RequestError("MANUAL_WATCHDOG_CONTRACT_MISSING")
            if action.action == ACTION_CLOSE_MARKET:
                tick = ticks.get(position.symbol)
                if tick is None:
                    raise MT5RequestError("MANUAL_WATCHDOG_TICK_MISSING")
                request = build_close_request(
                    broker_position_value, tick=tick, contract=contract,
                    constants=constants, policy=WATCHDOG_CLOSE_POLICY,
                )
                send = broker.close_position
            elif action.action == ACTION_MOVE_STOP:
                if action.stop_loss is None or position.take_profit is None:
                    raise MT5RequestError("MANUAL_WATCHDOG_MOVE_STOP_INCOMPLETE")
                request = build_protection_request(
                    broker_position_value,
                    stop_loss=Decimal(str(action.stop_loss)),
                    take_profit=Decimal(str(position.take_profit)),
                    contract=contract, constants=constants,
                )
                send = broker.update_protection
            else:
                raise MT5RequestError(f"MANUAL_WATCHDOG_UNKNOWN_ACTION:{action.action}")
            if not order_check_passed(broker.order_check(request)):
                raise MT5RequestError("MANUAL_WATCHDOG_ORDER_CHECK_FAILED")
            result = send(request)
            if not _send_accepted(result, constants):
                raise MT5RequestError("MANUAL_WATCHDOG_SEND_NOT_ACCEPTED")
        except Exception as exc:  # noqa: BLE001 - one ticket failure must not abort the sweep
            reason = (
                f"MANUAL_WATCHDOG_SEND_FAILED:{type(exc).__name__}"
                if not isinstance(exc, MT5RequestError)
                else str(exc)
            )
            failed.append(SweepTicketOutcome(ticket, action.action, reason))
            state_updates[ticket] = (action.action, reason)
            try:
                log_audit_event(
                    db_path, event_type="MANUAL_WATCHDOG_ACTION_FAILED",
                    source="manual_trade_watchdog", symbol=position.symbol,
                    entity_id=str(ticket),
                    payload={"action": action.action, "reason": reason,
                             "watchdog_reason": action.reason, "broker_send_attempted": True},
                )
            except Exception:  # noqa: BLE001, S110 - audit failure must not abort the sweep
                pass
            continue
        acted.append(SweepTicketOutcome(ticket, action.action, action.reason, sent=True))
        state_updates[ticket] = (action.action, action.reason)
        try:
            log_audit_event(
                db_path, event_type=event_type,
                source="manual_trade_watchdog", symbol=position.symbol,
                entity_id=str(ticket),
                payload={"action": action.action, "reason": action.reason,
                         "stop_loss": action.stop_loss,
                         "broker_send_attempted": True, "broker_accepted": True},
            )
        except Exception:  # noqa: BLE001 - audit failure must not abort the sweep
            failed.append(SweepTicketOutcome(ticket, action.action, "MANUAL_WATCHDOG_AUDIT_FAILED"))
            state_updates[ticket] = (action.action, "MANUAL_WATCHDOG_AUDIT_FAILED")

    try:
        with session(db_path) as con:
            for ticket, (last_action, last_reason) in state_updates.items():
                con.execute(
                    """UPDATE manual_watchdog_state_v2
                       SET last_seen_at_utc=?,last_action=?,last_action_at_utc=?,last_reason=?,active=1
                       WHERE account_fingerprint=? AND ticket=?""",
                    (now_iso, last_action, now_iso, last_reason, account_key, ticket),
                )
            for ticket in {t for t in first_seen if t not in seen_tickets}:
                con.execute(
                    "UPDATE manual_watchdog_state_v2 SET active=0,last_seen_at_utc=? WHERE account_fingerprint=? AND ticket=?",
                    (now_iso, account_key, ticket),
                )
    except Exception as exc:
        raise ManualWatchdogSweepError(
            f"MANUAL_WATCHDOG_STATE_UNAVAILABLE:{type(exc).__name__}"
        ) from exc

    result = SweepResult(
        scanned=scanned, manual=manual_count,
        acted=tuple(acted), held=tuple(held), skipped=tuple(skipped), failed=tuple(failed),
    )
    try:
        log_audit_event(
            db_path, event_type="MANUAL_WATCHDOG_SWEEP", source="manual_trade_watchdog",
            payload={"scanned": result.scanned, "manual": result.manual,
                     "acted": [{"ticket": o.ticket, "action": o.action, "reason": o.reason} for o in result.acted],
                     "held": len(result.held), "skipped": len(result.skipped),
                     "failed": [{"ticket": o.ticket, "action": o.action, "reason": o.reason} for o in result.failed]},
        )
    except Exception:  # noqa: BLE001, S110 - final audit failure must not lose the result
        pass
    return result
