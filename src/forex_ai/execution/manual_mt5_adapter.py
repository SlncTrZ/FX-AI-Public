"""MT5 request adapter for the isolated F10 coordinator; not auto-started.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:55
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from typing import Any

from forex_ai.execution.manual_close_claim import DefinitelyNotSent
from forex_ai.execution.manual_watchdog_sweep import WATCHDOG_CLOSE_POLICY
from forex_ai.execution.mt5 import MT5MarketRequestPolicy, build_close_request, order_check_passed
from forex_ai.integration.adapters import (
    broker_position,
    symbol_contract,
    tick_snapshot,
)
from forex_ai.risk.account_guard import assert_account_matches, canonical_account_fingerprint


class ManualMT5Adapter:
    """Build and preflight a broker close without inventing a trade identity."""

    def __init__(
        self, client: Any, *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        binding_path: Path | None = None,
    ):
        self.client = client
        self.clock = clock
        # A sandbox can bind its own journal/account without changing the
        # default production binding. None retains the existing live path.
        self.binding_path = binding_path
        self._checked: tuple[tuple[int, str, str], dict[str, Any]] | None = None

    def _validated_account(self) -> tuple[Mapping[str, Any], str]:
        account = self.client.account_info()
        if not account:
            raise RuntimeError("MANUAL_ACCOUNT_UNAVAILABLE")
        if self.binding_path is None:
            bound = assert_account_matches(account, require_binding=True)
        else:
            bound = assert_account_matches(account, path=self.binding_path, require_binding=True)
        if bound is None:
            raise RuntimeError("MANUAL_ACCOUNT_UNBOUND")
        return account, bound

    def fingerprint(self) -> str:
        _, bound = self._validated_account()
        return bound

    def journal_fingerprint(self) -> str:
        account, _ = self._validated_account()
        return canonical_account_fingerprint(account)

    def reconnect(self) -> bool:
        self._checked = None
        self._close_client()
        try:
            connected = bool(self.client.connect())
        except Exception:
            self._close_client()
            raise
        if not connected:
            self._close_client()
        return connected

    def _close_client(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass

    def positions(self) -> list[dict[str, Any]]:
        return self.client.positions()

    def attach_missing(self, db_path, position, fingerprint, owned, clock):
        from forex_ai.execution.manual_initial_protection import attach_missing
        return attach_missing(self, db_path, position, fingerprint, owned, clock)

    def attach_many(self, db_path, positions, fingerprint, owned, clock):
        """Use independent sessions for concurrent RPCs, never the parent's connection."""
        factory = getattr(self, 'bulk_client_factory', None)
        if len(positions) <= 1 or not callable(factory):
            return [self.attach_missing(db_path, p, fingerprint, owned, clock) for p in positions]

        def worker(position):
            child = None
            try:
                child = factory()
                if not child.connect():
                    return 'PROTECTION_UNVERIFIED'
                if getattr(self, 'bulk_demo_only', False) and int(child.account_info()['trade_mode']) != 0:
                    return 'ACCOUNT_DRIFT'
                make = getattr(self, 'bulk_worker_adapter_factory', None)
                adapter = make(child) if callable(make) else ManualMT5Adapter(
                    child, clock=self.clock, binding_path=self.binding_path,
                )
                if adapter.fingerprint() != fingerprint:
                    return 'ACCOUNT_DRIFT'
                # The owned callback may read the parent session; serialize it.
                def checked_owned():
                    with ownership_lock:
                        return owned()
                return adapter.attach_missing(db_path, position, fingerprint, checked_owned, clock)
            except Exception:
                return 'PROTECTION_UNVERIFIED'
            finally:
                if child is not None:
                    try:
                        child.close()
                    except Exception:
                        pass

        from threading import Lock
        ownership_lock = Lock()
        with ThreadPoolExecutor(max_workers=min(8, len(positions)), thread_name_prefix='f10-attach') as pool:
            return list(pool.map(worker, positions))

    def history_deals(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        return self.client.history_deals(start_ts, end_ts)

    def history_orders(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        return self.client.history_orders(start_ts, end_ts)

    def _fresh_tick(self, symbol: str) -> tuple[dict[str, Any], Any]:
        """Return a quote that is still executable now, not one reused from preflight."""
        quote = self.client.tick(symbol)
        if quote is None:
            raise RuntimeError("MANUAL_BROKER_CONTRACT_OR_TICK_UNAVAILABLE")
        captured_at = self.clock()
        tick = tick_snapshot(quote, symbol=symbol, captured_at_utc=captured_at)
        if not (0 <= (captured_at.timestamp() * 1000 - tick.time_msc) <= 5_000):
            raise RuntimeError("MANUAL_TICK_STALE_OR_FUTURE")
        return quote, tick

    def close_request(
        self, position: Mapping[str, Any], *, policy: MT5MarketRequestPolicy = WATCHDOG_CLOSE_POLICY,
        max_volume: bool = False,
    ) -> tuple[dict[str, Any], float]:
        symbol = str(position["symbol"])
        info = self.client.symbol_info(symbol)
        if info is None:
            raise RuntimeError("MANUAL_BROKER_CONTRACT_OR_TICK_UNAVAILABLE")
        constants = self.client.constants()
        trade_allowed = int(info["trade_mode"]) != int(constants["SYMBOL_TRADE_MODE_DISABLED"])
        market_allowed = bool(int(info["order_mode"]) & int(constants["SYMBOL_ORDER_MARKET"]))
        if not trade_allowed or not market_allowed:
            raise RuntimeError("MANUAL_MARKET_CLOSE_UNAVAILABLE")
        contract = symbol_contract(info, symbol=symbol, trade_allowed=trade_allowed,
                                   market_orders_allowed=market_allowed, session_open=True)
        _, tick = self._fresh_tick(symbol)
        broker_row = broker_position(position, buy_type=int(constants["POSITION_TYPE_BUY"]),
                                     sell_type=int(constants["POSITION_TYPE_SELL"]))
        if max_volume and broker_row.volume > contract.volume_max:
            raise RuntimeError("CLOSE_VOLUME_EXCEEDS_BROKER_LIMIT")
        request = build_close_request(
            broker_row,
            tick=tick, contract=contract, constants=self.client.execution_constants(),
            policy=policy,
        )
        return request, float(contract.point) * policy.deviation_points

    def check(self, position: Mapping[str, Any]) -> bool:
        self._checked = None
        request, _ = self.close_request(position)
        if not order_check_passed(self.client.order_check(request)):
            return False
        identity = (int(position["ticket"]), str(position["symbol"]), str(position["volume"]))
        self._checked = identity, request
        return True

    def send_many(
        self, positions: Sequence[Mapping[str, Any]], expected_fingerprint: str,
    ) -> list[dict[str, Any]]:
        """Bulk fan-out: concurrent independent MT5 sessions, per-ticket proof.

        This is NOT an atomic native broker bulk request. Every ticket has
        its own durable close claim before this method is called. Connections
        MUST NOT share the same RPyC classic session across threads.
        """
        factory = getattr(self, "bulk_client_factory", None)
        if not callable(factory) or not expected_fingerprint:
            raise RuntimeError("BULK_CLIENT_FACTORY_NOT_CONFIGURED")
        if not positions:
            return []
        max_workers = min(8, len(positions))
        require_demo = bool(getattr(self, "bulk_demo_only", False))

        def worker(position: Mapping[str, Any]) -> dict[str, Any]:
            ticket = int(position["ticket"])
            child = None
            try:
                child = factory()
                if not child.connect():
                    return {"ticket": ticket, "status": "UNKNOWN"}
                account = child.account_info()
                if not isinstance(account, dict):
                    return {"ticket": ticket, "status": "UNKNOWN"}
                if require_demo and int(account.get("trade_mode", -1)) != 0:
                    return {"ticket": ticket, "status": "UNKNOWN"}
                # A DEMO deployment may supply its own account-type fence
                # on every child adapter, including immediately before SEND.
                adapter_factory = getattr(self, "bulk_worker_adapter_factory", None)
                adapter = (
                    adapter_factory(child) if callable(adapter_factory)
                    else ManualMT5Adapter(
                        child, clock=self.clock, binding_path=self.binding_path,
                    )
                )
                if adapter.fingerprint() != expected_fingerprint:
                    return {"ticket": ticket, "status": "UNKNOWN"}
                # No external send has happened here; a failed first preflight
                # can safely release ONLY this ticket's unsent claim.
                try:
                    if not adapter.check(position):
                        return {
                            "ticket": ticket, "status": "NOT_SENT",
                            "reason": "PREFLIGHT_REJECTED",
                        }
                except Exception:
                    return {
                        "ticket": ticket, "status": "NOT_SENT",
                        "reason": "PREFLIGHT_REJECTED",
                    }
                sent_at = datetime.now(UTC)
                try:
                    response = adapter.send(position)
                except DefinitelyNotSent as exc:
                    return {
                        "ticket": ticket, "status": "NOT_SENT",
                        "reason": str(exc),
                    }
                except Exception:
                    # An exception AFTER invocation is not proof the broker
                    # rejected the close. Keep this ticket quarantined.
                    return {"ticket": ticket, "status": "UNKNOWN"}
                return {
                    "ticket": ticket, "status": "ACK",
                    "response": response,
                    "send_attempt_utc": sent_at.isoformat(),
                }
            except Exception:
                return {"ticket": ticket, "status": "UNKNOWN"}
            finally:
                if child is not None:
                    try:
                        child.close()
                    except Exception:
                        pass

        outcomes: list[dict[str, Any]] = []
        with ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="f10-close",
        ) as pool:
            tasks = [pool.submit(worker, dict(p)) for p in positions]
            for done in as_completed(tasks):
                outcomes.append(done.result())
        return outcomes

    def send(self, position: Mapping[str, Any]) -> dict[str, Any] | None:
        checked = self._checked
        self._checked = None
        identity = (int(position["ticket"]), str(position["symbol"]), str(position["volume"]))
        if checked is None or checked[0] != identity:
            raise DefinitelyNotSent("PREFLIGHT_MISMATCH")
        self.fingerprint()
        # Re-read after preflight: the owner may have attached SL/TP or closed
        # the position while MT5 was checking the request.
        rows = self.client.positions()
        if not isinstance(rows, list):
            raise DefinitelyNotSent("POSITION_UNAVAILABLE")
        matches = [row for row in rows if int(row["ticket"]) == identity[0]]
        if len(matches) != 1:
            raise DefinitelyNotSent("POSITION_UNAVAILABLE")
        fresh = matches[0]
        try:
            sl, tp = float(fresh["sl"]), float(fresh["tp"])
            if (str(fresh["symbol"]) != identity[1]
                    or Decimal(str(fresh["volume"])) != Decimal(identity[2])
                    or int(fresh["magic"]) != 0
                    or int(fresh["type"]) != int(position["type"])
                    or fresh.get("identifier") != position.get("identifier")
                    or fresh.get("price_open") != position.get("price_open")
                    or sl != float(position["sl"]) or tp != float(position["tp"])
                    or str(fresh.get("comment") or "") != str(position.get("comment") or "")
                    or not isfinite(sl) or not isfinite(tp) or sl < 0 or tp < 0
                    or (sl > 0 and tp > 0)):
                raise DefinitelyNotSent("POSITION_CHANGED")
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise DefinitelyNotSent("POSITION_CHANGED") from exc
        # The checked request carries a price from preflight. Re-validate the
        # quote now so a delayed check cannot send a stale price.
        try:
            quote, _ = self._fresh_tick(identity[1])
            info = self.client.symbol_info(identity[1])
            if info is None:
                raise DefinitelyNotSent("QUOTE_UNAVAILABLE")
            point = Decimal(str(info.get("trade_tick_size") or info["point"]))
            allowed = point * int(WATCHDOG_CLOSE_POLICY.deviation_points)
            requested = Decimal(str(checked[1]["price"]))
            current = Decimal(str(quote["bid"] if int(fresh["type"]) == 0 else quote["ask"]))
            request = checked[1]
            if abs(current - requested) > allowed:
                # Volatile instruments (e.g. BTC) can move beyond a narrow
                # deviation while order_check runs. Rebuild the *exact* close
                # request from the same freshly verified position and a new
                # live tick; do not send the stale preflight request.
                request, _ = self.close_request(fresh)
                if not order_check_passed(self.client.order_check(request)):
                    raise DefinitelyNotSent("QUOTE_RECHECK_REJECTED")
        except DefinitelyNotSent:
            raise
        except (KeyError, TypeError, ValueError, InvalidOperation, RuntimeError) as exc:
            raise DefinitelyNotSent("QUOTE_UNAVAILABLE") from exc
        return self.client.close_position(request)
