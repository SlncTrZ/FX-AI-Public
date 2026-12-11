"""Keylevel Breakout — self-contained XAUUSD/M30 Strategy Package evaluator.

Wing: code | Topic: strategy_package | Updated: 2026-11-25 13:22

Evaluator moved verbatim from the reviewed built-in source `src/forex_ai/strategy/v3/plugins/keylevel_breakout.py`;
signal rules, indicators and SL/TP math are unchanged. FX-AI owns financial
authority; this package carries no certification and no trade grant.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from pydantic import BaseModel

from forex_ai.strategy.v3.base import BaseStrategy, register_strategy
from forex_ai.strategy.contracts import (
    CandidateEnvelope,
    DecisionEvidence,
    Invalidation,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    build_candidate,
)
from forex_ai.strategy.common.session_filter import check_session_filter
from forex_ai.strategy.common.h1_bias import evaluate_h1_trend_bias
from forex_ai.strategy.common.sl_normalization import (
    resolve_symbol_min_stop,
    resolve_symbol_sl_buffer,
    resolve_broker_stop_floor,
    resolve_symbol_sl_bounds,
)
from forex_ai.strategy.common.sizing import extract_proposed_sizing
from forex_ai.strategy.common.keylevel_detector import extract_structure
from forex_ai.market.indicators import *
from forex_ai.market.candles import *

UTC = timezone.utc

class _Evaluator(BaseStrategy):
    def history_requirements(self, params: Any) -> dict[str, int]:
        p = params.model_dump() if hasattr(params, "model_dump") else dict(params)
        dtf = str(p.get("decision_timeframe") or ("M15" if "keylevel_breakout" == "btc_squeeze_breakout" else "M5"))
        period_candidates = [
            int(val)
            for k, val in p.items()
            if isinstance(val, (int, float))
            and not isinstance(val, bool)
            and (k.endswith("_period") or k.endswith("_bars"))
            and not k.startswith("h1_")
            and not k.startswith("h4_")
        ]
        left_right = int(p.get("left_bars", 0)) + int(p.get("right_bars", 0))
        if left_right > 0:
            period_candidates.append(left_right + 10)
        decision_bars = max([60, *(c + 30 for c in period_candidates)])
        if "keylevel_breakout" == "ichimoku_mtf":
            decision_bars = max(decision_bars, int(p.get("span_b_period", 52)) + int(p.get("displacement", 26)) + 1)
        if "keylevel_breakout" == "supertrend_stoch_rsi":
            decision_bars = max(
                decision_bars,
                int(p.get("stoch_rsi_rsi_period", 14))
                + int(p.get("stoch_rsi_stoch_period", 14))
                + int(p.get("stoch_rsi_k_period", 3))
                + int(p.get("stoch_rsi_d_period", 3))
                + 30,
            )
        reqs = {dtf: decision_bars}

        h1_required_default = "keylevel_breakout" not in (
            "smc_pro_fvg",
            "supertrend_stochastic",
            "pro_volatility_expansion",
            "super_nova",
            "macro_fundamental_event",
        )
        needs_h1 = bool(p.get("require_h1_trend", h1_required_default)) or "keylevel_breakout" in (
            "mtf_trend_continuation",
            "ichimoku_mtf",
            "keylevel_breakout",
        )
        if needs_h1:
            default_slow = 200 if "keylevel_breakout" in ("supertrend_stochastic", "keylevel_breakout", "btc_squeeze_breakout") else 50
            fast_p = int(p.get("h1_ema_fast_period", 20))
            slow_p = int(p.get("h1_ema_slow_period", default_slow))
            adx_p = int(p.get("h1_adx_period", 14)) * 2
            h1_bars = max(55, fast_p, slow_p, adx_p) + 20
            bias_tf = str(p.get("bias_timeframe", "H1"))
            reqs[bias_tf] = max(reqs.get(bias_tf, 0), h1_bars)

        if "keylevel_breakout" in ("keylevel_breakout", "pro_volatility_expansion"):
            reqs["M30"] = max(reqs.get("M30", 0), 80)

        return reqs

    def evaluate(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        return _enforce_sl_bounds(snapshot, config, self._evaluate_raw(snapshot, config, now_utc))

    def _evaluate_raw(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        p = config.parameters
        # Ho tro ca M15 va M30
        tf_name = str(p.get("decision_timeframe", "M30"))
        tf = snapshot.timeframes.get(tf_name)
        left_bars = int(p.get("left_bars", 15))
        right_bars = int(p.get("right_bars", 5))
        atr_period = int(p.get("atr_period", 14))
        min_bars = max(40, left_bars + right_bars + 20, atr_period + 2)
        if not tf or len(tf.closed_bars) < min_bars:
            evidence = DecisionEvidence(("INSUFFICIENT_CLOSED_BARS",), {"min_required": min_bars})
            return StrategyResult(None, None, evidence, ("INSUFFICIENT_CLOSED_BARS",))
    
        bars = tf.closed_bars
        latest = bars[-1]
        prev = bars[-2]
    
        # 1. Bo loc Phien: Chi giao dich phien Au - My & Rollover blackout
        allowed, session_details = check_session_filter(now_utc, snapshot.symbol, p)
        if not allowed:
            evidence = DecisionEvidence(("SESSION_OR_ROLLOVER_BLACKOUT",), session_details)
            return StrategyResult(None, None, evidence, ("SESSION_OR_ROLLOVER_BLACKOUT",))
    
        # 2. Bo loc Trend Bias tren H1 (EMA 50 / 200 tren H1, fail-closed warm-up khi bat)
        h1_bias, h1_err = evaluate_h1_trend_bias(
            snapshot, p, default_required=False, default_fast=50, default_slow=200
        )
        if h1_err is not None:
            evidence = DecisionEvidence(("H1_TREND_UNAVAILABLE",), h1_err)
            return StrategyResult(None, None, evidence, ("H1_TREND_UNAVAILABLE",))
    
        # 3. Bot tu dong tinh toan Keylevel va Trendline
        highs = [b.high for b in bars]
        lows = [b.low for b in bars]
        struct = extract_structure(highs, lows, left_bars=left_bars, right_bars=right_bars)
    
        if struct.resistance is None or struct.support is None:
            evidence = DecisionEvidence(("NO_KEYLEVEL_FOUND",), {})
            return StrategyResult(None, None, evidence, ("NO_KEYLEVEL_FOUND",))
    
        side: str | None = None
        trigger_type = "NONE"
    
        # A. Pha vo Keylevel ngang (Horizontal Support / Resistance Breakout)
        curr_bar_idx = len(bars) - 1
        if prev.close <= struct.resistance and latest.close > struct.resistance and h1_bias in ("UP", "IGNORED"):
            side = "BUY"
            trigger_type = "KEYLEVEL_RESISTANCE_BREAKOUT"
        elif prev.close >= struct.support and latest.close < struct.support and h1_bias in ("DOWN", "IGNORED"):
            side = "SELL"
            trigger_type = "KEYLEVEL_SUPPORT_BREAKOUT"
    
        # B. Pha vo Trendline cheo (Trendline Breakout)
        if side is None:
            if struct.resistance_trendline is not None and h1_bias in ("UP", "IGNORED"):
                tl_price = struct.resistance_trendline.price_at(curr_bar_idx)
                if prev.close <= tl_price and latest.close > tl_price:
                    side = "BUY"
                    trigger_type = "TRENDLINE_RESISTANCE_BREAKOUT"
            elif struct.support_trendline is not None and h1_bias in ("DOWN", "IGNORED"):
                tl_price = struct.support_trendline.price_at(curr_bar_idx)
                if prev.close >= tl_price and latest.close < tl_price:
                    side = "SELL"
                    trigger_type = "TRENDLINE_SUPPORT_BREAKOUT"
    
        if side is None:
            evidence = DecisionEvidence(("NO_BREAKOUT_SIGNAL",), {"res": struct.resistance, "sup": struct.support})
            return StrategyResult(None, None, evidence, ("NO_BREAKOUT_SIGNAL",))
    
        # 4. Tinh toan SL/TP DONG THEO KEYLEVEL THUC TE tren entry_exec (tach biet signal_reference_price)
        from forex_ai.strategy.common.sl_normalization import resolve_symbol_min_stop
    
        atr_val = atr(bars[:-1], atr_period)
        configured_min_stop = float(p.get("min_stop_distance", 0.0))
        sym_floor = resolve_symbol_min_stop(snapshot.symbol, configured_min_stop, snapshot=snapshot)
        min_dist = max(configured_min_stop, sym_floor, atr_val)
        signal_reference_price = float(latest.close)
    
        if side == "BUY":
            entry_exec = float(snapshot.ask) if snapshot.ask > 0 else signal_reference_price
            sl = min(struct.support, entry_exec - min_dist)
            sl_dist = entry_exec - sl
            # TP dong lay theo bien do swing doi dien hoac 2.0 * SL
            tp_dist = max(struct.resistance - struct.support if struct.resistance > struct.support else 0, sl_dist * 2.0)
            tp = entry_exec + tp_dist
        else:
            entry_exec = float(snapshot.bid) if snapshot.bid > 0 else signal_reference_price
            sl = max(struct.resistance, entry_exec + min_dist)
            sl_dist = sl - entry_exec
            tp_dist = max(struct.resistance - struct.support if struct.resistance > struct.support else 0, sl_dist * 2.0)
            tp = entry_exec - tp_dist
    
        # Explicit research target overrides legacy structural TP only when configured.
        if p.get("target_r") is not None:
            tp = entry_exec + sl_dist * float(p["target_r"]) * (1 if side == "BUY" else -1)
    
        evidence = DecisionEvidence(
            ("KEYLEVEL_SIGNAL_CONFIRMED",),
            {
                "side": side,
                "trigger_type": trigger_type,
                "signal_reference_price": signal_reference_price,
                "entry_exec": entry_exec,
                "entry": entry_exec,
                "spread_at_signal": round(float(snapshot.ask - snapshot.bid), 8),
                "sl": sl,
                "tp": tp,
                "resistance": struct.resistance,
                "support": struct.support,
                "h1_bias": h1_bias,
            },
        )
    
        expiry = now_utc + timedelta(minutes=int(p.get("expiry_minutes", 120)))
        sizing = extract_proposed_sizing(p)
        candidate = build_candidate(
        proposed_volume=sizing.get("proposed_volume"),
        sizing_mode=sizing.get("sizing_mode"),
        proposed_risk_pct=sizing.get("proposed_risk_pct"),
            snapshot=snapshot,
            config=config,
            side=side,
            entry=entry_exec,
            stop_loss=sl,
            take_profit=tp,
            generated_at_utc=now_utc,
            expires_at_utc=expiry,
            evidence=evidence,
            decision_timeframe=tf_name,
        )
    
        return StrategyResult(candidate, None, evidence, ("KEYLEVEL_SIGNAL_CONFIRMED",))

# --- Package binding: exact identity/scope, then the unchanged evaluator.
from forex_ai.strategy.contracts import DecisionEvidence, StrategyResult
from forex_ai.strategy.scope import market_scope_reason

from .parameters import Parameters


@register_strategy("xauusd_m30_keylevel_breakout", "2.0.0", Parameters,
                   symbols=("XAUUSD",), signal_clock="closed_bar",
                   description="Keylevel Breakout XAUUSD/M30 scoped package")
class Strategy(_Evaluator):
    """Package binding: exact identity/scope, then the unchanged evaluator."""

    def evaluate(self, snapshot, config, now_utc):
        if (config.version.strategy_id != self.metadata.strategy_id
                or config.version.version != self.metadata.version
                or config.symbols != self.metadata.symbols
                or config.parameters.get("decision_timeframe") != "M30"):
            reason = "PACKAGE_BINDING_MISMATCH"
        else:
            reason = market_scope_reason(config, snapshot)
        if reason:
            return StrategyResult(None, None, DecisionEvidence((reason,), {}), (reason,))
        return super().evaluate(snapshot, config, now_utc)

def _enforce_sl_bounds(snapshot: MarketSnapshot, config: StrategyConfig, result: StrategyResult) -> StrategyResult:
    if result.candidate is None:
        return result
    from forex_ai.market.indicators import atr as _sl_atr
    from forex_ai.strategy.common.sl_normalization import resolve_symbol_sl_bounds

    sl_dist = abs(float(result.candidate.reference_entry) - float(result.candidate.stop_loss))
    tf = snapshot.timeframes.get((config.parameters or {}).get('decision_timeframe', '')) or next(iter(snapshot.timeframes.values()), None)
    bars = getattr(tf, "closed_bars", ()) if tf is not None else ()
    atr_val = _sl_atr(bars[:-1], 14) if len(bars) > 15 else 0.0
    eff_atr = atr_val if atr_val > 0 else max(sl_dist / 3.0, 1e-6)
    min_sl_dist, max_sl_dist = resolve_symbol_sl_bounds(
        snapshot,
        dict(config.parameters or {}),
        atr_val=eff_atr,
        legacy_xau_min_sl=1.0,
        legacy_xau_max_sl=25.0,
        default_max_sl_atr=8.0,
    )
    if sl_dist > max_sl_dist:
        ev = DecisionEvidence(
            ("INVALID_RISK_RANGE",),
            {"risk": sl_dist, "min_allowed": min_sl_dist, "max_allowed": max_sl_dist},
        )
        return StrategyResult(None, None, ev, ("INVALID_RISK_RANGE",))
    return result
