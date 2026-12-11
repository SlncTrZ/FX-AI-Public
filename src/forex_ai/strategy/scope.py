"""Technical new-entry scope; never a financial or certification authority."""
from __future__ import annotations

import re
from forex_ai.mt5.symbols import canonical_instrument, normalize_symbol
from forex_ai.strategy.contracts import CandidateEnvelope, MarketSnapshot, StrategyConfig


def configured_scope_reason(config: StrategyConfig) -> str | None:
    symbols = getattr(config, "symbols", ())
    if not symbols:
        return "SYMBOL_SCOPE_UNASSIGNED"
    if len(symbols) != 1:
        return "SYMBOL_SCOPE_MULTIPLE"
    try:
        normalize_symbol(symbols[0])
    except (TypeError, ValueError):
        return "SYMBOL_SCOPE_UNASSIGNED"
    tf = getattr(config, "parameters", {}).get("decision_timeframe")
    if not isinstance(tf, str) or not re.fullmatch(r"(?:MN|M|H|D|W)[1-9][0-9]*", tf):
        return "DECISION_TIMEFRAME_UNASSIGNED"
    return None


def symbol_scope_reason(config: StrategyConfig, symbol: str, *,
                        canonical_symbol: str | None = None) -> str | None:
    """Only explicit single-instrument scope; no strategy-type fallback."""
    reason = configured_scope_reason(config)
    if reason:
        return reason
    try:
        allowed = normalize_symbol(config.symbols[0])
        broker = normalize_symbol(symbol)
        canonical = normalize_symbol(canonical_symbol) if canonical_symbol is not None else broker
    except (TypeError, ValueError):
        return "SYMBOL_SCOPE_MISMATCH"
    if canonical != allowed:
        return "SYMBOL_SCOPE_MISMATCH"
    if canonical_symbol is not None:
        # Custom aliases require verified account mapping. A recognizable
        # conflicting instrument or USD/USDT substitution is never valid.
        actual_identity = canonical_instrument(symbol)
        expected_identity = canonical_instrument(canonical) or canonical
        if actual_identity is not None and actual_identity != expected_identity:
            return "SYMBOL_MAPPING_IDENTITY_MISMATCH"
        if canonical.endswith("USD") and broker.startswith(canonical + "T"):
            return "SYMBOL_MAPPING_IDENTITY_MISMATCH"
    return None


def market_scope_reason(config: StrategyConfig, market: MarketSnapshot) -> str | None:
    decision_tf = getattr(config, "parameters", {}).get("decision_timeframe")
    if any(key != frame.timeframe and key != decision_tf
           for key, frame in market.timeframes.items()):
        return "MARKET_TIMEFRAME_KEY_MISMATCH"
    canonical = market.metadata.get("canonical_symbol")
    if canonical is not None and market.metadata.get("broker_symbol") != market.symbol:
        return "SYMBOL_MAPPING_IDENTITY_MISMATCH"
    reason = symbol_scope_reason(config, market.symbol, canonical_symbol=canonical)
    if reason:
        return reason
    tf = config.parameters["decision_timeframe"]
    frame = market.timeframes.get(tf)
    if frame is None or not frame.closed_bars:
        return "DECISION_TIMEFRAME_UNAVAILABLE"
    if frame.timeframe != tf:
        return "DECISION_TIMEFRAME_MISMATCH"
    return None


def entry_scope_reason(config: StrategyConfig, *, symbol: str,
                       decision_timeframe: str | None, expected_symbol: str,
                       candidate_canonical: str | None = None,
                       verified_canonical: str | None = None) -> str | None:
    """Compare frozen scope against current instance and fresh broker mapping."""
    if symbol != expected_symbol:
        return "CANDIDATE_SYMBOL_MISMATCH"
    if verified_canonical is not None:
        try:
            frozen = normalize_symbol(candidate_canonical if candidate_canonical is not None else symbol)
            if frozen != normalize_symbol(verified_canonical):
                return "SYMBOL_MAPPING_IDENTITY_MISMATCH"
        except (TypeError, ValueError):
            return "SYMBOL_MAPPING_IDENTITY_MISMATCH"
    reason = symbol_scope_reason(
        config, symbol,
        canonical_symbol=verified_canonical if verified_canonical is not None else candidate_canonical,
    )
    if reason:
        return reason
    if decision_timeframe != config.parameters["decision_timeframe"]:
        return "DECISION_TIMEFRAME_MISMATCH"
    return None


def candidate_scope_reason(config: StrategyConfig, candidate: CandidateEnvelope,
                           market: MarketSnapshot) -> str | None:
    reason = market_scope_reason(config, market)
    if reason:
        return reason
    if (candidate.strategy_id != config.version.strategy_id
            or candidate.strategy_version != config.version.version
            or (candidate.instance_id or candidate.strategy_id) != config.resolved_instance_id
            or candidate.strategy_config_fingerprint != config.fingerprint
            or candidate.market_snapshot_fingerprint != market.decision_fingerprint):
        return "CANDIDATE_SCOPE_IDENTITY_MISMATCH"
    return entry_scope_reason(
        config, symbol=candidate.symbol, decision_timeframe=candidate.decision_timeframe,
        expected_symbol=market.symbol, candidate_canonical=candidate.canonical_symbol,
        verified_canonical=market.metadata.get("canonical_symbol"),
    )
