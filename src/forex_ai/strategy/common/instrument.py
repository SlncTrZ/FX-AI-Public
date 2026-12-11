"""Canonical instrument identity and per-account broker symbol resolution.

Policy (Owner, 2026-11-20, F08): a strategy declares a *canonical instrument*
(``XAUUSD``), never a broker-suffixed contract (``XAUUSDm`` / ``XAUUSDc`` /
any fixed suffix). The broker symbol is resolved at runtime from the connected
account: explicit ``FOREX_AI_SYMBOL_MAP`` entry first, then an unambiguous
broker alias; ambiguous resolution fails closed instead of guessing.

Updated: 2026-11-20.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from forex_ai.mt5.symbols import (
    CANONICAL_INSTRUMENTS, INSTRUMENT_ALIASES, _MAX_BROKER_SUFFIX,
    canonical_instrument, resolve_account_symbol,
)

def instrument_matches(symbol: str | None, instrument: str) -> bool:
    """True when ``symbol`` denotes ``instrument`` under any broker suffix."""
    want = canonical_instrument(instrument) or str(instrument or "").strip().upper()
    if not want:
        return False
    got = canonical_instrument(symbol)
    return got is not None and got == want


def _normalize_available(available: Iterable[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in available or ():
        if isinstance(item, Mapping):
            name = str(item.get("name") or "").strip()
            if name:
                out.append(dict(item))
        else:
            name = str(item or "").strip()
            if name:
                out.append({"name": name})
    return out


def resolve_instrument_symbol(
    instrument: str,
    available: Iterable[Any],
    account: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve the live broker symbol for ``instrument`` on this account.

    Fails closed (``None``) when the account has no explicit mapping and more
    than one broker alias could match, so a strategy never silently trades the
    wrong contract.
    """
    canonical = canonical_instrument(instrument) or str(instrument or "").strip().upper()
    if not canonical:
        return None
    return resolve_account_symbol(canonical, _normalize_available(available), dict(account or {}))
