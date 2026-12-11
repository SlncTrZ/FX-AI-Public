"""Verified broker exposure plus the durable reservation ledger.

No ownership is inferred from a symbol or comment: only an exact, unique
account-scoped persisted order/position ticket with matching side and symbol
can link the two sources. Broker-only exposures remain in capacity.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from typing import Mapping

from forex_ai.risk.portfolio_arbiter import (
    DEFAULT_SYMBOL_CORRELATION_GROUPS, UNKNOWN_CONSERVATIVE_GROUP, normalize_symbol,
)

UNKNOWN = UNKNOWN_CONSERVATIVE_GROUP.upper()


@dataclass(frozen=True)
class BrokerExposure:
    kind: str
    ticket: int
    symbol: str
    side: str
    risk: D
    group: str

    def __post_init__(self):
        if (self.kind not in {"position", "order"} or self.ticket <= 0
                or not self.symbol or self.side not in {"BUY", "SELL"}
                or not self.group or not self.risk.is_finite() or self.risk < 0):
            raise ValueError("BROKER_EXPOSURE_INVALID")


@dataclass(frozen=True)
class CapacityEvidence:
    account_fingerprint: str
    currency: str
    captured_at: datetime
    expires_at: datetime
    profile_fingerprint: str
    equity: D
    total_budget: D
    correlated_budget: D
    max_orders: int
    margin_free: D
    min_margin_reserve: D
    hard_trade_budget: D | None
    exposures: tuple[BrokerExposure, ...]
    enforce_total_budget: bool = True
    enforce_correlated_budget: bool = True

    def assert_current(self, *, account_fingerprint: str, currency: str, now: datetime):
        if self.account_fingerprint != account_fingerprint or self.currency.upper() != currency.upper():
            raise ValueError("CAPACITY_ACCOUNT_MISMATCH")
        if (self.captured_at.tzinfo is None or self.expires_at.tzinfo is None
                or not self.captured_at <= now < self.expires_at):
            raise ValueError("CAPACITY_EVIDENCE_STALE")
        values = (self.equity,self.total_budget,self.correlated_budget,self.margin_free,self.min_margin_reserve)
        if (any(not v.is_finite() or v < 0 for v in values)
                or min(self.equity,self.total_budget,self.correlated_budget) <= 0
                or self.max_orders <= 0 or not self.profile_fingerprint
                or (self.hard_trade_budget is not None and
                    (not self.hard_trade_budget.is_finite() or self.hard_trade_budget <= 0))):
            raise ValueError("CAPACITY_EVIDENCE_INVALID")
        keys = [(e.kind,e.ticket) for e in self.exposures]
        if len(keys) != len(set(keys)):
            raise ValueError("BROKER_EXPOSURE_DUPLICATE")


def build_capacity_evidence(*, account, profile, context, calc_profit,
                            symbol_aliases: Mapping[str,str] | None = None,
                            groups: Mapping[str,str] | None = None) -> CapacityEvidence:
    """Use the same native-money loss basis as BrokerAwareRiskEngine.

    Unknown correlation is the existing arbiter's conservative pool. Missing
    or unpriced broker exposure is not silently treated as zero.
    """
    aliases = dict(symbol_aliases or {})
    group_map = dict(DEFAULT_SYMBOL_CORRELATION_GROUPS)
    group_map.update(groups or {})
    def group(symbol, explicit):
        return str(explicit or group_map.get(normalize_symbol(symbol,symbol_aliases=aliases)) or UNKNOWN).upper()

    def loss(side,symbol,volume,entry,stop):
        try:
            v, e, s = D(str(volume)),D(str(entry)),D(str(stop))
            if any(not a.is_finite() or a <= 0 for a in (v,e,s)):
                raise ValueError("invalid geometry")
            pnl = D(str(calc_profit(side,symbol,v,e,s)))
            risk = max(D(0),-pnl)+profile.conservative_fee_per_lot*v
            if not pnl.is_finite() or not risk.is_finite():
                raise ValueError("invalid loss")
            return risk
        except Exception as exc:
            raise ValueError("BROKER_EXPOSURE_UNPRICED") from exc

    exposures = []
    known = set()
    for item in context.existing_positions:
        pos = item.position
        exposures.append(BrokerExposure("position",int(pos.ticket),pos.symbol,pos.side,
            loss(pos.side,pos.symbol,pos.volume,pos.price_current,pos.sl),
            group(pos.symbol,item.correlation_group)))
        known.add(item.intent_id)
    for order in context.pending_exposures:
        ident = order.intent_id
        if not ident.startswith("broker-order:") or not ident.split(":")[-1].isdigit():
            raise ValueError("BROKER_PENDING_IDENTITY_UNAVAILABLE")
        exposures.append(BrokerExposure("order",int(ident.split(":")[-1]),order.symbol,order.side,
            loss(order.side,order.symbol,order.volume,order.entry,order.stop_loss),
            group(order.symbol,order.correlation_group)))
        known.add(ident)
    if set(context.active_intent_ids)-known:
        raise ValueError("UNQUANTIFIED_ACTIVE_EXPOSURE")
    equity = D(str(account.equity))
    total = equity*profile.max_total_open_risk_pct/D(100)
    if profile.max_total_open_risk_amount is not None:
        total = min(total,profile.max_total_open_risk_amount)
    corr = min(total,equity*profile.max_correlated_risk_pct/D(100))
    trade = [v for v in (
        equity*profile.max_risk_per_trade_pct/D(100) if profile.max_risk_per_trade_pct is not None else None,
        profile.max_risk_per_trade_amount,
    ) if v is not None]
    has_total_cap = (profile.max_total_open_risk_pct < D("100")) or (profile.max_total_open_risk_amount is not None)
    has_corr_cap = profile.max_correlated_risk_pct < D("100")
    at=account.captured_at_utc.astimezone(timezone.utc)
    return CapacityEvidence(account.identity_fingerprint,str(account.currency),at,
        at+timedelta(seconds=int(getattr(profile,"max_quote_age_seconds",30))),profile.fingerprint,
        equity,total,corr,profile.max_active_orders,D(str(account.margin_free)),
        equity*profile.min_margin_reserve_pct/D(100),min(trade) if trade else None,
        tuple(exposures),
        enforce_total_budget=has_total_cap,
        enforce_correlated_budget=has_corr_cap)


def union_capacity_rows(rows, evidence: CapacityEvidence):
    """Combine active ledger rows with priced broker evidence.

    Match explicit broker tickets only. A linked row keeps max(reserved,
    observed sum), including any still-unresolved portion. One reservation
    with multiple observed entities still counts every broker entity.
    Unmatched ledger/UNKNOWN and external broker entities remain additive.
    """
    materialized = [dict(row) for row in rows]
    links = {}
    for i,row in enumerate(materialized):
        if row["state"] not in {"INFLIGHT","OPEN"}:
            continue
        for kind,field in (("order","broker_order_ticket"),("position","broker_position_ticket")):
            ticket=row.get(field)
            if ticket is not None:
                links.setdefault((kind,int(ticket)),[]).append(i)
    observed = {}
    external = []
    for e in evidence.exposures:
        linked=links.get((e.kind,e.ticket),[])
        if len(linked)>1:
            raise ValueError("BROKER_EXPOSURE_LINK_AMBIGUOUS")
        if not linked:
            external.append({"strategy_id":None,"correlation_group":e.group,
                "basket_id":None,"broker_symbol":e.symbol,"side":e.side,
                "risk_amount":e.risk,"margin_required":D(0),"state":"BROKER"})
            continue
        i=linked[0]
        row=materialized[i]
        if row["broker_symbol"] != e.symbol or row["side"] != e.side:
            raise ValueError("BROKER_EXPOSURE_LINK_MISMATCH")
        if str(row["correlation_group"]).upper()!=e.group:
            # A different group cannot be silently chosen as the less
            # restrictive classification. Unknown is counted in every group.
            row["correlation_group"]=UNKNOWN
        observed.setdefault(i,[]).append(e)
    for i,items in observed.items():
        row=materialized[i]
        row["risk_amount"]=max(D(str(row["risk_amount"])),sum((e.risk for e in items),D(0)))
        for _ in items[1:]:
            external.append({"strategy_id":row["strategy_id"],"correlation_group":row["correlation_group"],
                "basket_id":row["basket_id"],"broker_symbol":row["broker_symbol"],"side":row["side"],
                "risk_amount":D(0),"margin_required":D(0),"state":"BROKER"})
    return materialized+external


def shared_capacity_reasons(rows, *, group: str, evidence: CapacityEvidence):
    """Account caps over the same transaction-local exposure union."""
    totals={}
    total=margin=D(0)
    for row in rows:
        risk=D(str(row["risk_amount"]))
        m=D(str(row["margin_required"]))
        if not risk.is_finite() or risk<0 or not m.is_finite() or m<0:
            raise ValueError("CAPACITY_LEDGER_INVALID")
        total+=risk
        g=str(row["correlation_group"] or UNKNOWN).upper()
        if g in {"UNKNOWN","UNGROUPED"}:
            g=UNKNOWN
        totals[g]=totals.get(g,D(0))+risk
        if row["state"] in {"PENDING","INFLIGHT"}:
            margin+=m
    unknown=totals.get(UNKNOWN,D(0))
    # Check every group, including those not represented by the new entry.
    # A pre-existing account breach is not a license to add new risk.
    reasons=[]
    if len(rows)>evidence.max_orders: reasons.append("MAX_ACTIVE_ORDERS")
    if evidence.enforce_total_budget and total>evidence.total_budget: reasons.append("TOTAL_OPEN_RISK_LIMIT")
    known_max=max((v for k,v in totals.items() if k!=UNKNOWN),default=D(0))
    if evidence.enforce_correlated_budget and known_max+unknown>evidence.correlated_budget: reasons.append("CORRELATED_RISK_LIMIT")
    if evidence.margin_free-margin<evidence.min_margin_reserve: reasons.append("MARGIN_RESERVE_LIMIT")
    return tuple(reasons)
