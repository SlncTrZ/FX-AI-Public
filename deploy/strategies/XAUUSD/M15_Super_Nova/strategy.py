"""Super Nova — self-contained XAUUSD/M15 Strategy Package evaluator.

Wing: code | Topic: strategy_package | Updated: 2026-11-25 13:22

Evaluator moved verbatim from the reviewed built-in source `src/forex_ai/strategy/v3/plugins/super_nova.py`;
signal rules, indicators and SL/TP math are unchanged. FX-AI owns financial
authority; this package carries no certification and no trade grant.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import sqlite3
from typing import Any

from forex_ai.strategy.contracts import DecisionEvidence, Invalidation, MarketSnapshot, StrategyConfig, StrategyResult, build_candidate, fingerprint

SID = "super_nova"
D = Decimal
UTC = timezone.utc


def no_setup(reason, **values):
    return StrategyResult(None, None, DecisionEvidence((reason,), values), (reason,))


def price_targets(*, side, entry, sl_distance, tp_distance):
    """Fixed distances in broker symbol PRICE units; never account-currency PnL."""
    values = (entry, sl_distance, tp_distance)
    if side not in ("BUY", "SELL") or any(not x.is_finite() or x <= 0 for x in values):
        raise ValueError("SUPERNOVA_PRICE_DISTANCE_INVALID")
    direction = D("1") if side == "BUY" else D("-1")
    sl = entry - direction * sl_distance
    tp = entry + direction * tp_distance
    if sl <= 0 or tp <= 0:
        raise ValueError("SUPERNOVA_PRICE_TARGET_UNREPRESENTABLE")
    return sl, tp


def _gold_target(market, now, step, stop, default):
    """Scale the target by recent true range, retaining the reference on short history."""
    frame = market.timeframes.get('M15')
    bars = frame.closed_bars[-15:] if frame else ()
    if len(bars) < 15:
        return default, None
    if bars[-1].time_utc + timedelta(minutes=15) > min(now, market.captured_at_utc):
        raise ValueError('SUPERNOVA_UNCLOSED_BAR')
    ranges = [max(b.high, a.close) - min(b.low, a.close) for a, b in zip(bars, bars[1:])]
    atr = D(str(sum(ranges) / len(ranges)))
    distance = min(default * 2, max(stop, atr * default / stop))
    return (distance // step) * step, atr


def evidence_current(con,data,symbol,now,max_age):
    """Latest symbol snapshot only; missing/changed evidence never resurrects an old5/5."""
    row=con.execute("SELECT payload_json FROM audit_events WHERE event_type='STRATEGY_CONDITIONS_SNAPSHOT' AND symbol=? ORDER BY id DESC LIMIT 1",(symbol,)).fetchone()
    if not row:return False
    try:
        snapshot=json.loads(row[0]);at=datetime.fromisoformat(snapshot["observed_at"]).astimezone(UTC)
        if snapshot.get("market_state")!="ACTIVE" or not 0<=(now-at).total_seconds()<=max_age:return False
        return any(r.get("strategy_id")==data.get("strategy_id") and r.get("side")==data.get("side") and
                   r.get("evidence_fingerprint")==data.get("evidence_fingerprint") and r.get("passed")==5 and
                   r.get("total")==5 and r.get("eligible_for_d3") is True for r in snapshot["rows"])
    except (ValueError,TypeError,KeyError):return False


def assert_source_current(db_path,candidate_id,config,now):
    with sqlite3.connect(db_path,timeout=3) as con:
        row=con.execute("SELECT payload_json FROM scan_records_v1 WHERE candidate_id=? ORDER BY observed_at_utc DESC LIMIT 1",(candidate_id,)).fetchone()
        if not row:raise ValueError("SUPERNOVA_SOURCE_MISSING")
        evidence=json.loads(row[0])["evidence"]["values"]
        source=con.execute("SELECT symbol,payload_json FROM audit_events WHERE id=? AND event_type='STRATEGY_CONDITION_REVIEW'",(evidence["source_audit_id"],)).fetchone()
        if not source:raise ValueError("SUPERNOVA_SOURCE_MISSING")
        data=json.loads(source[1]);at=datetime.fromisoformat(data["observed_at"]).astimezone(UTC)
        if (not at<=now<datetime.fromisoformat(data["valid_until"]).astimezone(UTC) or
            (now-at).total_seconds()>config.parameters["max_signal_age_seconds"] or
            not evidence_current(con,data,source[0],now,config.parameters["max_signal_age_seconds"])):
            raise ValueError("SUPERNOVA_SOURCE_EXPIRED_OR_CHANGED")


def evaluate(market, config, now_utc, *, db_path=None, account=None, contract=None, calc_profit=None):
    if any(v is None for v in (db_path,account,contract,calc_profit)):
        return no_setup("SUPERNOVA_CONTEXT_REQUIRED")
    p=config.parameters;now=now_utc.astimezone(UTC)
    from forex_ai.risk.portfolio_arbiter import normalize_symbol
    symbol=market.symbol
    canonical_symbol=normalize_symbol(str(market.metadata.get("canonical_symbol") or symbol))
    asset="xau" if canonical_symbol in {"XAUUSD","XAUUSDM","XAUUSDC"} else "btc" if canonical_symbol in {"BTCUSD","BTCUSDM","BTCUSDC"} else None
    if asset is None: return no_setup("SUPERNOVA_SYMBOL_UNSUPPORTED")
    age=(now.timestamp()*1000-market.market_time_msc)/1000
    if not 0<=age<=p["max_tick_age_seconds"]: return no_setup("SUPERNOVA_STALE_TICK")
    volume=D(str(p["fixed_lot"]));step=D(str(contract.trade_tick_size or contract.point))
    if not step.is_finite() or step <= 0:
        return no_setup("SUPERNOVA_TICK_SIZE_UNAVAILABLE")
    if not D(str(contract.volume_min))<=volume<=D(str(contract.volume_max)) or (volume-D(str(contract.volume_min)))%D(str(contract.volume_step)):
        return no_setup("SUPERNOVA_FIXED_VOLUME_INVALID")
    with sqlite3.connect(db_path,timeout=3) as con:
        rows=con.execute("SELECT id,timestamp_utc,payload_json FROM audit_events WHERE event_type='STRATEGY_CONDITION_REVIEW' AND symbol=? ORDER BY id DESC LIMIT 256",(symbol,)).fetchall()
        seen_sources=set()
        for audit_id,ingested,raw in rows:
            try:
                data=json.loads(raw)
                source_key=(data["strategy_id"],data["side"],data["evidence_fingerprint"])
                if source_key in seen_sources:continue
                seen_sources.add(source_key)
                if not evidence_current(con,data,symbol,now,p["max_signal_age_seconds"]):continue
                probability=data.get("choice_probability")
                if type(probability) not in (int,float) or not math.isfinite(probability) or not data.get("confidence_floor",.75)<=probability<=1:continue
                if not data.get("model_fingerprint") or data["model_fingerprint"]=="UNAVAILABLE" or not data.get("input_fingerprint"):continue
                observed=datetime.fromisoformat(data["observed_at"]).astimezone(UTC)
                completed=datetime.fromisoformat(data["completed_at"]).astimezone(UTC)
                expiry=datetime.fromisoformat(data["valid_until"]).astimezone(UTC)
                confidence=data.get("confidence")
                checks=data.get("checks",[])
                if (data.get("strategy_id")==SID or data.get("status")!="REVIEWED" or
                    data.get("confirmed") is not True or data.get("passed")!=5 or data.get("total")!=5 or
                    len(checks)!=5 or len({c["id"] for c in checks})!=5 or any(c["status"]!="PASS" for c in checks) or
                    type(confidence) not in (int,float) or not math.isfinite(confidence) or not p["confidence_min"]<confidence<=1 or
                    not observed<=completed<=datetime.fromisoformat(ingested).astimezone(UTC)<=now or
                    not 0<=(now-observed).total_seconds()<=p["max_signal_age_seconds"] or now>=expiry):continue
                side=data["side"]
                if side not in ("BUY","SELL") or data["choice"]!={"BUY":"BULLISH","SELL":"BEARISH"}[side]:continue
                # One entry per source strategy/bar/side, not per inference UUID.
                closes=sorted({datetime.fromisoformat(c["closed_utc"]).astimezone(UTC).isoformat() for c in checks})
                if any(datetime.fromisoformat(t)>observed for t in closes):continue
                key=fingerprint({"strategy":SID,"source_strategy":data["strategy_id"],"symbol":symbol,
                                 "side":side,"timeframe":data["timeframe"],"closed_bars":closes})
                if con.execute("SELECT 1 FROM strategy_opportunities_v1 WHERE opportunity_key=?",(key,)).fetchone():continue
                entry=D(str(market.ask if side=="BUY" else market.bid))
                if entry%step: return no_setup("SUPERNOVA_ENTRY_TICK_ALIGNMENT")
                sl_distance=D(str(p[asset+"_sl_usd"]))
                tp_distance=D(str(p[asset+"_tp_usd"]))
                if asset == 'xau' and sl_distance >= 12:
                    return no_setup('XAU_STOP_STRUCTURE_TOO_WIDE')
                target_atr = None
                if asset == 'xau':
                    tp_distance, target_atr = _gold_target(market, now, step, sl_distance, tp_distance)
                sl,tp=price_targets(side=side,entry=entry,sl_distance=sl_distance,tp_distance=tp_distance)
                if sl%step or tp%step:
                    return no_setup("SUPERNOVA_TARGET_TICK_ALIGNMENT")
                min_distance=D(max(contract.trade_stops_level,contract.trade_freeze_level))*D(str(contract.point))
                close_quote=D(str(market.bid if side=="BUY" else market.ask))
                stop_distance=close_quote-sl if side=="BUY" else sl-close_quote
                target_distance=tp-close_quote if side=="BUY" else close_quote-tp
                if min(stop_distance,target_distance)<=0 or min(stop_distance,target_distance)<min_distance:
                    return no_setup("SUPERNOVA_BROKER_STOP_DISTANCE")
                evidence=DecisionEvidence(("SUPERNOVA_5_OF_5","SUPERNOVA_D3_CONFIRMED","FIXED_LOT_EXPERIMENT"),
                    {"source_audit_id":audit_id,"source_strategy_id":data["strategy_id"],"source_input_fingerprint":data["input_fingerprint"],
                     "source_model_fingerprint":data["model_fingerprint"],"source_evidence_fingerprint":data["evidence_fingerprint"],
                     "confidence":confidence,"fixed_lot":str(volume),
                     "sl_price_distance":str(sl_distance),"tp_price_distance":str(tp_distance),
                     "target_atr":str(target_atr) if target_atr is not None else None,
                     "target_tick_size":str(step),
                     "target_unit":"SYMBOL_PRICE","account_currency":account.currency,
                     "sizing_basis":"FIXED_LOT_EXPERIMENT"})
                candidate=build_candidate(snapshot=market,config=config,side=side,entry=float(entry),stop_loss=float(sl),take_profit=float(tp),
                    generated_at_utc=now,expires_at_utc=expiry,evidence=evidence,decision_timeframe=p["decision_timeframe"])
                cid=fingerprint({"opportunity_key":key})[:32]
                candidate=replace(candidate,candidate_id=cid,correlation_id="candidate-"+cid,opportunity_key=key)
                return StrategyResult(candidate,Invalidation("STOP_LOSS",float(sl),"FIXED_PRICE_STOP"),evidence)
            except (KeyError,TypeError,ValueError,ArithmeticError) as exc:
                if isinstance(exc,ValueError) and str(exc) in {"SUPERNOVA_PRICE_DISTANCE_INVALID","SUPERNOVA_PRICE_TARGET_UNREPRESENTABLE","SUPERNOVA_UNCLOSED_BAR"}:
                    return no_setup(str(exc))
                continue
    return no_setup("SUPERNOVA_NO_FRESH_CONFIRMED_5_OF_5")


def validate_cash_targets(candidate,config,*,account,entry,calc_profit,evidence=None):
    """Validate the price offsets against the original sealed signal evidence.

    Account currency and broker profit output never scale XAU/BTC price levels.
    The execution caller still checks fresh risk, margin and broker constraints.
    """
    p=config.parameters
    asset="xau" if candidate.symbol.upper().startswith("XAU") else "btc"
    try:
        distance = D(str(p[asset+"_tp_usd"]))
        if asset == 'xau' and evidence is not None:
            if evidence.evidence_hash != candidate.evidence_hash:
                return 'SUPERNOVA_PRICE_TARGET_DRIFT'
            distance = D(evidence.values['tp_price_distance'])
        expected_sl,expected_tp=price_targets(
            side=candidate.side,
            entry=D(str(entry)),
            sl_distance=D(str(p[asset+"_sl_usd"])),
            tp_distance=distance,
        )
        actual_sl=D(str(candidate.stop_loss))
        actual_tp=D(str(candidate.take_profit))
        tolerance=D(str(p["price_money_tolerance_usd"]))
        if (not actual_sl.is_finite() or not actual_tp.is_finite()
                or not tolerance.is_finite() or tolerance < 0
                or abs(actual_sl-expected_sl)>tolerance
                or abs(actual_tp-expected_tp)>tolerance):
            return "SUPERNOVA_PRICE_TARGET_DRIFT"
    except (KeyError,TypeError,ValueError,ArithmeticError):
        return "SUPERNOVA_PRICE_TARGET_DRIFT"
    return None


from forex_ai.strategy.v3.base import BaseStrategy, register_strategy

class _Evaluator(BaseStrategy):
    """Self-contained Strategy V3 plugin for super_nova."""

    def history_requirements(self, params: Any) -> dict[str, int]:
        p = params.model_dump() if hasattr(params, 'model_dump') else dict(params)
        dtf = str(p.get('decision_timeframe') or 'M5')
        return {dtf: 60}

    def evaluate(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        # evaluate expects optional db_path, account, contract, calc_profit
        # When called through V3 pipeline, check context for bindings
        db_path = getattr(config, 'db_path', None) or snapshot.context.get('db_path')
        account = getattr(config, 'account', None) or snapshot.context.get('account')
        contract = getattr(config, 'contract', None) or snapshot.context.get('contract')
        calc_profit = getattr(config, 'calc_profit', None) or snapshot.context.get('calc_profit')
        return evaluate(snapshot, config, now_utc, db_path=db_path, account=account, contract=contract, calc_profit=calc_profit)

# --- Package binding: exact identity/scope, then the unchanged evaluator.
from forex_ai.strategy.contracts import DecisionEvidence, StrategyResult
from forex_ai.strategy.scope import market_scope_reason

from .parameters import Parameters


@register_strategy("xauusd_m15_super_nova", "2.0.0", Parameters,
                   symbols=("XAUUSD",), signal_clock="closed_bar",
                   description="Super Nova XAUUSD/M15 scoped package")
class Strategy(_Evaluator):
    """Package binding: exact identity/scope, then the unchanged evaluator."""

    def evaluate(self, snapshot, config, now_utc):
        if (config.version.strategy_id != self.metadata.strategy_id
                or config.version.version != self.metadata.version
                or config.symbols != self.metadata.symbols
                or config.parameters.get("decision_timeframe") != "M15"):
            reason = "PACKAGE_BINDING_MISMATCH"
        else:
            reason = market_scope_reason(config, snapshot)
        if reason:
            return StrategyResult(None, None, DecisionEvidence((reason,), {}), (reason,))
        return super().evaluate(snapshot, config, now_utc)
