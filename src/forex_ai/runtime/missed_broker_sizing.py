"""Missed Broker Sizing — Read-only fill/exit valuation using fresh or historical broker evidence.
Wing: runtime | Topic: missed_broker_sizing | Updated: 2026-12-10 15:08
"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3

from forex_ai.config import load_risk_profile
from forex_ai.mt5.contracts import canonical_fingerprint
from forex_ai.risk.missed_sizing import MissedSizingInput, calculate_missed_sizing
from forex_ai.risk.tiered_compound import resolve_level_baseline
from forex_ai.runtime.level_reset import recorded_baseline

UTC = timezone.utc
MAX_VALUATION_AGE_SECONDS = 5


class BrokerMissedValuation:
    def __init__(self, client, db_path: Path):
        self.client = client
        self.db_path = db_path

    def fresh(self, event_time):
        observed = datetime.now(UTC)
        if event_time.tzinfo is None or not 0 <= (observed - event_time).total_seconds() <= MAX_VALUATION_AGE_SECONDS:
            raise ValueError("HISTORICAL_ACCOUNT_SNAPSHOT_UNAVAILABLE")
        return observed

    def _resolve_equity_for_event(self, setup, account, fingerprint: str, event_time):
        observed = datetime.now(UTC)
        if event_time.tzinfo is None or event_time > observed:
            raise ValueError("HISTORICAL_ACCOUNT_SNAPSHOT_UNAVAILABLE")
        if (observed - event_time).total_seconds() <= MAX_VALUATION_AGE_SECONDS:
            return Decimal(str(account["equity"])), observed
        existing_sizing = setup.payload.get("sizing") if isinstance(setup.payload, dict) else None
        if isinstance(existing_sizing, dict) and existing_sizing.get("account_identity_fingerprint") == fingerprint:
            raw_eq = existing_sizing.get("equity_before_entry") or setup.payload.get("equity")
            if raw_eq is not None:
                eq = Decimal(str(raw_eq))
                if eq.is_finite() and eq > 0:
                    return eq, observed
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            row = con.execute(
                "SELECT equity, timestamp FROM accounts WHERE login=? AND server=? AND currency=? "
                "AND julianday(timestamp)<=julianday(?) ORDER BY julianday(timestamp) DESC, snapshot_id DESC LIMIT 1",
                (account["login"], account["server"], account["currency"], event_time.astimezone(UTC).isoformat()),
            ).fetchone()
        if row is not None and row[0] is not None:
            eq = Decimal(str(row[0]))
            if eq.is_finite() and eq > 0:
                return eq, datetime.fromisoformat(str(row[1])).astimezone(UTC)
        raise ValueError("HISTORICAL_ACCOUNT_SNAPSHOT_UNAVAILABLE")

    def _resolve_balance_for_event(self, setup, account, fingerprint: str, event_time):
        observed = datetime.now(UTC)
        if event_time.tzinfo is None or event_time > observed:
            raise ValueError("HISTORICAL_ACCOUNT_SNAPSHOT_UNAVAILABLE")
        if (observed - event_time).total_seconds() <= MAX_VALUATION_AGE_SECONDS and account.get("balance") is not None:
            bal = Decimal(str(account["balance"]))
            if bal.is_finite() and bal > 0:
                return bal, observed
        existing_sizing = setup.payload.get("sizing") if isinstance(setup.payload, dict) else None
        if isinstance(existing_sizing, dict) and (
            existing_sizing.get("account_identity_fingerprint") == fingerprint
            or setup.payload.get("account_identity_fingerprint") == fingerprint
        ):
            raw_bal = existing_sizing.get("balance_before_entry") or (
                existing_sizing.get("equity") if setup.payload.get("capital_basis") == "balance" else None
            )
            if raw_bal is not None:
                bal = Decimal(str(raw_bal))
                if bal.is_finite() and bal > 0:
                    return bal, observed
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            row = con.execute(
                "SELECT balance, timestamp FROM accounts WHERE login=? AND server=? AND currency=? "
                "AND julianday(timestamp)<=julianday(?) ORDER BY julianday(timestamp) DESC, snapshot_id DESC LIMIT 1",
                (account["login"], account["server"], account["currency"], event_time.astimezone(UTC).isoformat()),
            ).fetchone()
        if row is not None and row[0] is not None:
            bal = Decimal(str(row[0]))
            if bal.is_finite() and bal > 0:
                return bal, datetime.fromisoformat(str(row[1])).astimezone(UTC)
        raise ValueError("HISTORICAL_ACCOUNT_SNAPSHOT_UNAVAILABLE")

    def _account(self, setup):
        account = self.client.account_info()
        if not account or not all(account.get(k) for k in ("login", "server", "currency")):
            raise ValueError("SHADOW_ACCOUNT_IDENTITY_UNAVAILABLE")
        fingerprint = canonical_fingerprint({
            "login": int(account["login"]), "server": account["server"], "currency": account["currency"],
        })
        expected = setup.payload.get("account_identity_fingerprint")
        if not expected or fingerprint != expected or account["currency"] != setup.payload.get("account_currency"):
            raise ValueError("SHADOW_ACCOUNT_IDENTITY_MISMATCH")
        return account, fingerprint

    def profit(self, side, symbol, volume, entry, exit_price):
        constants = self.client.constants()
        kind = constants["ORDER_TYPE_BUY" if side == "BUY" else "ORDER_TYPE_SELL"]
        value = self.client.order_calc_profit(kind, symbol, float(volume), float(entry), float(exit_price))
        if value is None or not Decimal(str(value)).is_finite():
            raise ValueError("BROKER_PROFIT_UNAVAILABLE")
        return Decimal(str(value))

    def fill(self, setup, entry, event_time):
        account, fingerprint = self._account(setup)
        equity, account_observed_at = self._resolve_equity_for_event(setup, account, fingerprint, event_time)
        contract = self.client.symbol_info(setup.symbol)
        profile = load_risk_profile(symbol=setup.symbol)
        with closing(sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            baseline = recorded_baseline(
                con, login=account["login"], server=account["server"], currency=account["currency"],
                as_of=event_time,
            )
        v0, source = resolve_level_baseline(baseline, None)
        if not contract or v0 is None:
            raise ValueError("FILL_SIZING_EVIDENCE_UNAVAILABLE")
        payload = setup.payload if isinstance(setup.payload, dict) else {}
        if payload.get("capital_policy_error"):
            raise ValueError(str(payload["capital_policy_error"]))
        cap_candidates = (
            [profile.max_risk_per_trade_pct]
            if profile.max_risk_per_trade_pct is not None
            else []
        )
        if payload.get("max_risk_per_trade_pct") is not None:
            cap_candidates.append(Decimal(str(payload["max_risk_per_trade_pct"])))
        effective_cap = min(cap_candidates) if cap_candidates else None
        owner_sizing_budget = payload.get("owner_sizing_budget") is True
        owner_account_ceiling = None
        if owner_sizing_budget:
            owner_pct = Decimal(str(payload["owner_account_cap_pct"]))
            if profile.max_risk_per_trade_pct is not None:
                owner_pct = min(owner_pct, profile.max_risk_per_trade_pct)
            owner_account_ceiling = equity * owner_pct / Decimal("100")
            for cash_cap in (payload.get("owner_cash_cap"), profile.max_risk_per_trade_amount):
                if cash_cap is not None:
                    owner_account_ceiling = min(owner_account_ceiling, Decimal(str(cash_cap)))
        allow_min_lot = payload.get("allow_forced_min_lot")
        allow_forced_min_lot = True if allow_min_lot is None else bool(allow_min_lot)
        basis_equity = equity
        capital_basis = payload.get("capital_basis")
        if capital_basis == "balance":
            basis_equity, account_observed_at = self._resolve_balance_for_event(setup, account, fingerprint, event_time)
        elif capital_basis == "allocated" and payload.get("allocated_capital_amount") is not None:
            alloc = Decimal(str(payload["allocated_capital_amount"]))
            if alloc.is_finite() and alloc > 0:
                basis_equity = alloc
        evidence = calculate_missed_sizing(MissedSizingInput(
            symbol=setup.symbol, side=setup.side, entry_price=Decimal(str(entry)),
            stop_loss=Decimal(str(setup.stop_loss)), equity=basis_equity,
            initial_deposit=v0,
            contract_size=Decimal(str(contract["trade_contract_size"])),
            volume_min=Decimal(str(contract["volume_min"])), volume_max=Decimal(str(contract["volume_max"])),
            volume_step=Decimal(str(contract["volume_step"])), point=Decimal(str(contract["point"])),
            digits=int(contract["digits"]), max_risk_per_trade_pct=effective_cap,
            conservative_fee_per_lot=profile.conservative_fee_per_lot,
            allow_forced_min_lot=allow_forced_min_lot,
            sizing_mode=payload.get("sizing_mode"),
            proposed_risk_pct=Decimal(str(payload["proposed_risk_pct"])) if payload.get("proposed_risk_pct") is not None else None,
            fixed_lot=Decimal(str(payload["fixed_lot"])) if payload.get("fixed_lot") is not None else None,
            level_policy=payload.get("level_policy"),
            owner_sizing_budget=owner_sizing_budget, owner_account_ceiling=owner_account_ceiling,
        ), calc_profit=self.profit).to_evidence_dict()
        self._account(setup)
        verified_at = datetime.now(UTC)
        return {
            **evidence,
            "level_baseline_source": source,
            "account_identity_fingerprint": fingerprint,
            "event_time_utc": event_time.astimezone(UTC).isoformat(),
            "account_observed_at_utc": account_observed_at.isoformat(),
            "verified_at_utc": verified_at.isoformat(),
        }

    def exit(self, setup, entry, exit_price, event_time):
        observed = datetime.now(UTC)
        if event_time.tzinfo is None or event_time > observed:
            raise ValueError("HISTORICAL_ACCOUNT_SNAPSHOT_UNAVAILABLE")
        _, fingerprint = self._account(setup)
        sizing = setup.payload["sizing"]
        if sizing.get("account_identity_fingerprint") != fingerprint:
            raise ValueError("SHADOW_FILL_IDENTITY_UNVERIFIED")
        result = self.profit(
            setup.side, setup.symbol, Decimal(sizing["final_volume"]),
            Decimal(str(entry)), Decimal(str(exit_price)),
        )
        self._account(setup)
        verified_at = datetime.now(UTC)
        setup.payload["exit_valuation"] = {
            "account_identity_fingerprint": fingerprint,
            "event_time_utc": event_time.astimezone(UTC).isoformat(),
            "verified_at_utc": verified_at.isoformat(),
        }
        return float(result)
