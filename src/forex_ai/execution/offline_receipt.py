"""Check normalized, pre-authorized execution evidence; never reads live stores.

Each leg must be extracted from independent same-revision source records. This
checks coherence, not exporter authenticity, broker permission or profitability.
Supports complete, single-entry/single-exit bot-only chains; other patterns
are explicitly unqualified, not converted into a zero or counted as losses.
"""
import re
from datetime import datetime, timedelta
from decimal import Context, Decimal, InvalidOperation, localcontext


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("INVALID_RECEIPT_DIGEST")
    return value


def _number(value):
    if not isinstance(value, str) or not re.fullmatch(r"-?\d{1,18}(\.\d{1,12})?", value):
        raise ValueError("INVALID_DECIMAL")
    return Decimal(value)


def _time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("INVALID_TIMESTAMP")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("TIMESTAMP_NOT_UTC")
    return stamp


def verify_execution_chain(receipt, *, expected_sha, expected_account, not_before, as_of):
    """Return a code-only verdict; do not emit amounts, IDs or broker details."""
    try:
        if not_before.utcoffset() is None or as_of.utcoffset() is None or not_before > as_of:
            raise ValueError("INVALID_WINDOW")
        if not re.fullmatch(r"[a-f0-9]{40}", expected_sha):
            raise ValueError("INVALID_EXPECTED_REVISION")
        if receipt["schema"] != "fxai.execution_chain.v1":
            return "UNSUPPORTED_SCHEMA"
        sizing, request, entry, exit_, risk, reconciliation = (
            receipt[k] for k in ("sizing", "request", "entry", "exit", "fill_risk", "reconcile")
        )
        rows = (sizing, request, entry, exit_, risk, reconciliation)
        if any(row["revision"] != expected_sha or _id(row["account"]) != _id(expected_account) for row in rows):
            return "REVISION_OR_ACCOUNT_MISMATCH"
        # Stable graph links, not a nearest-in-time join.
        edges = (
            (sizing["candidate"], request["candidate"]),
            (sizing["reservation"], request["reservation"]),
            (request["request_digest"], risk["request_digest"]),
            (request["order"], entry["order"]),
            (request["intent"], risk["intent"]),
            (request["intent"], reconciliation["intent"]),
            (entry["position"], exit_["position"]),
            (entry["position"], reconciliation["position"]),
            (entry["deal"], risk["entry_deal"]),
            (entry["deal"], reconciliation["entry_deal"]),
            (exit_["deal"], reconciliation["exit_deal"]),
        )
        if any(_id(a) != _id(b) for a, b in edges) or entry["deal"] == exit_["deal"]:
            return "BROKEN_IDENTITY_CHAIN"
        # Normalize authorship from corroborated entry/exit evidence, never
        # assume a bot exit from the entry magic or an unclassified SL deal.
        if receipt["origin"] != "NATURAL" or entry["actor"] != "BOT" or exit_["actor"] != "BOT":
            return "NON_BOT_OR_UNPROVEN_ORIGIN"
        if (reconciliation["state"] != "CLOSED_MATCHED" or reconciliation["deal_count"] != 2
                or type(reconciliation["deal_count"]) is not int):
            return "INCOMPLETE_OR_UNSUPPORTED_RECONCILIATION"
        t0, t1, t2, t3, t4, t5 = (_time(row["observed_at"]) for row in rows)
        if not (not_before <= t0 <= t1 <= t2 < t3 <= t5 <= as_of and t2 <= t4 <= t5):
            return "STALE_OR_UNORDERED_EVIDENCE"
        quantity = _number(sizing["lots"])
        if quantity <= 0 or any(_number(row["lots"]) != quantity for row in (request, entry, exit_)):
            return "UNSUPPORTED_OR_MISMATCHED_LOTS"
        if sizing["side"] not in {"BUY", "SELL"} or sizing["side"] != request["side"]:
            return "SIDE_MISMATCH"
        if any(_number(sizing[key]) != _number(request[key]) for key in ("stop_loss", "take_profit")):
            return "STRATEGY_LEVEL_MISMATCH"
        if _number(entry["fill_price"]) <= 0 or _number(exit_["fill_price"]) <= 0:
            return "INVALID_FILL_PRICE"
        currency = sizing["currency"]
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
            return "INVALID_CURRENCY"
        if any(row["currency"] != currency for row in (entry, exit_, risk, reconciliation)):
            return "CURRENCY_MISMATCH"
        approved = _number(sizing["approved_loss"])
        actual = _number(risk["actual_loss"])
        if approved <= 0 or actual <= 0 or _number(risk["approved_loss"]) != approved:
            return "RISK_LINK_MISMATCH"
        if risk["reason"] != ("ACTUAL_FILL_RISK_EXCEEDS_APPROVAL" if actual > approved else "WITHIN_APPROVAL"):
            return "RISK_CLASSIFICATION_MISMATCH"
        charges = ("commission_signed", "swap_signed", "fee_signed")
        # Seven signed terms, each at most 18 integer and 12 fractional digits.
        # Reserve one carry digit even when the caller uses a lower precision.
        with localcontext(Context(prec=31)):
            expected_net = _number(exit_["gross_profit"]) + sum(
                _number(row[field]) for row in (entry, exit_) for field in charges
            )
        if _number(reconciliation["net_after_costs"]) != expected_net:
            return "COST_RECONCILIATION_MISMATCH"
        return "COHERENT_EXCESS_FILL_RISK" if actual > approved else "COHERENT_OFFLINE_ONLY"
    except (AttributeError, TypeError, KeyError, ValueError, InvalidOperation, OverflowError):
        return "MALFORMED_OR_MISSING_EVIDENCE"
