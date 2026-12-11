"""Unit tests for P0 account_fingerprint parity across guard, fences, and manual watchdog."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from forex_ai.execution.claims import MutationOperation, ensure_claims_schema
from forex_ai.execution.fences import FenceContext, _check_control_and_unknown, _has_unresolved_state
from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
from forex_ai.execution.manual_watchdog_sweep import load_owned_position_identity
from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import AccountSnapshot
from forex_ai.risk.account_guard import (
    AccountBindingError,
    account_fingerprint,
    bind_account,
    canonical_account_fingerprint,
)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
RAW_ACCOUNT = {
    "login": 26090401,
    "server": "Exness-MT5Trial9",
    "currency": "USD",
    "balance": 10000.0,
    "equity": 10000.0,
    "leverage": 100,
}
OTHER_ACCOUNT = {
    "login": 99999999,
    "server": "Exness-MT5Trial9",
    "currency": "USD",
}


class _FakeMT5Client:
    def __init__(self, account: dict[str, object]) -> None:
        self._account = account

    def account_info(self) -> dict[str, object]:
        return dict(self._account)


def test_canonical_account_fingerprint_matches_account_snapshot_and_differs_from_legacy() -> None:
    snap = AccountSnapshot(
        login=int(RAW_ACCOUNT["login"]),
        server=str(RAW_ACCOUNT["server"]),
        currency=str(RAW_ACCOUNT["currency"]),
        balance=float(RAW_ACCOUNT["balance"]),
        equity=float(RAW_ACCOUNT["equity"]),
        leverage=int(RAW_ACCOUNT["leverage"]),
        captured_at_utc=NOW,
    )
    canonical_fp = canonical_account_fingerprint(RAW_ACCOUNT)
    legacy_fp = account_fingerprint(RAW_ACCOUNT)

    assert canonical_fp == snap.identity_fingerprint
    assert canonical_fp != legacy_fp
    assert canonical_account_fingerprint({**RAW_ACCOUNT, "login": str(RAW_ACCOUNT["login"])}) == canonical_fp

    with pytest.raises(AccountBindingError, match="ACCOUNT_IDENTITY_UNAVAILABLE"):
        canonical_account_fingerprint({"login": 26090401, "server": "Exness-MT5Trial9"})
    with pytest.raises(AccountBindingError, match="ACCOUNT_IDENTITY_UNAVAILABLE"):
        canonical_account_fingerprint({"login": "not-an-int", "server": "Exness-MT5Trial9", "currency": "USD"})


@pytest.mark.parametrize("table_name,state", [
    ("execution_mutations_v1", "SEND_STARTED"),
    ("execution_mutations_v1", "UNKNOWN"),
    ("execution_claims_v1", "SEND_STARTED"),
    ("execution_claims_v1", "UNKNOWN"),
])
def test_fences_has_unresolved_state_matches_canonical_and_legacy_fingerprints(
    tmp_path: Path, table_name: str, state: str,
) -> None:
    db_path = tmp_path / "fences.db"
    initialize(db_path)
    ensure_claims_schema(db_path)
    canonical_fp = canonical_account_fingerprint(RAW_ACCOUNT)
    legacy_fp = account_fingerprint(RAW_ACCOUNT)
    other_fp = canonical_account_fingerprint(OTHER_ACCOUNT)

    with session(db_path) as con:
        if table_name == "execution_mutations_v1":
            con.execute(
                """INSERT INTO execution_mutations_v1(
                    mutation_id, intent_id, account_fingerprint, operation_type,
                    idempotency_key, state, request_sha256, request_json,
                    created_at_utc, updated_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    "mut-1", "intent-other", canonical_fp, "ENTRY",
                    "idem-mut-1", state, "sha", "{}",
                    NOW.isoformat(), NOW.isoformat(),
                ),
            )
        else:
            con.execute(
                """INSERT INTO execution_claims_v1(
                    claim_id, account_fingerprint, candidate_id, intent_id,
                    idempotency_key, worker_id, fence_digest, state,
                    lease_expires_at_utc, claimed_at_utc, updated_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "claim-1", canonical_fp, "cand-other", "intent-other",
                    "idem-claim-1", "worker-1", "digest", state,
                    NOW.isoformat(), NOW.isoformat(), NOW.isoformat(),
                ),
            )

    # Single legacy fingerprint misses canonical row; tuple (canonical, legacy) detects it.
    _, other_legacy_only = _has_unresolved_state(
        db_path,
        operation=MutationOperation.ENTRY,
        intent_id="intent-current",
        ignore_intent_id=None,
        account_fp=legacy_fp,
        allow_unrelated_in_emergency=False,
    )
    assert other_legacy_only is False

    _, other_with_pair = _has_unresolved_state(
        db_path,
        operation=MutationOperation.ENTRY,
        intent_id="intent-current",
        ignore_intent_id=None,
        account_fp=(canonical_fp, legacy_fp),
        allow_unrelated_in_emergency=False,
    )
    assert other_with_pair is True

    _, other_foreign = _has_unresolved_state(
        db_path,
        operation=MutationOperation.ENTRY,
        intent_id="intent-current",
        ignore_intent_id=None,
        account_fp=(other_fp,),
        allow_unrelated_in_emergency=False,
    )
    assert other_foreign is False

    # _check_control_and_unknown derives (canonical, legacy) from ctx.account_info.
    reasons: list[str] = []
    ctx = FenceContext(
        db_path=db_path,
        operation=MutationOperation.ENTRY,
        intent_id="intent-current",
        candidate_id="cand-current",
        symbol="XAUUSDc",
        side="BUY",
        volume=Decimal("0.01"),
        now_utc=NOW,
        execution_enabled=True,
        account_info=RAW_ACCOUNT,
    )
    status = _check_control_and_unknown(ctx, MutationOperation.ENTRY, reasons, legacy_fp)
    assert status == "blocked"
    assert "UNRESOLVED_UNKNOWN" in reasons


def test_load_owned_position_identity_retains_canonical_owned_and_excludes_foreign(tmp_path: Path) -> None:
    db_path = tmp_path / "watchdog.db"
    initialize(db_path)
    ensure_claims_schema(db_path)

    binding_path = tmp_path / "account_fingerprint"
    bind_account(RAW_ACCOUNT, path=binding_path)
    adapter = ManualMT5Adapter(_FakeMT5Client(RAW_ACCOUNT), binding_path=binding_path)

    canonical_fp = canonical_account_fingerprint(RAW_ACCOUNT)
    legacy_fp = account_fingerprint(RAW_ACCOUNT)
    foreign_fp = canonical_account_fingerprint(OTHER_ACCOUNT)

    assert adapter.fingerprint() == legacy_fp
    assert adapter.journal_fingerprint() == canonical_fp

    with session(db_path) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id, candidate_id, idempotency_key, symbol, side, volume,
                entry, stop_loss, take_profit, state, created_at_utc,
                broker_order_ticket, broker_position_ticket, filled_volume, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "intent-own", "cand-own", "idem-own", "XAUUSDc", "BUY", "0.01",
                "3700", "3695", "3715", "RECONCILED", NOW.isoformat(),
                101, 5001, "0.01", NOW.isoformat(),
            ),
        )
        con.execute(
            """INSERT INTO execution_claims_v1(
                claim_id, account_fingerprint, candidate_id, intent_id,
                idempotency_key, worker_id, fence_digest, state,
                lease_expires_at_utc, claimed_at_utc, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "claim-own", canonical_fp, "cand-own", "intent-own",
                "idem-claim-own", "worker-1", "fence", "FILLED",
                NOW.isoformat(), NOW.isoformat(), NOW.isoformat(),
            ),
        )
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id, candidate_id, idempotency_key, symbol, side, volume,
                entry, stop_loss, take_profit, state, created_at_utc,
                broker_order_ticket, broker_position_ticket, filled_volume, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "intent-foreign", "cand-foreign", "idem-foreign", "XAUUSDc", "BUY", "0.01",
                "3700", "3695", "3715", "RECONCILED", NOW.isoformat(),
                102, 5002, "0.01", NOW.isoformat(),
            ),
        )
        con.execute(
            """INSERT INTO execution_claims_v1(
                claim_id, account_fingerprint, candidate_id, intent_id,
                idempotency_key, worker_id, fence_digest, state,
                lease_expires_at_utc, claimed_at_utc, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "claim-foreign", foreign_fp, "cand-foreign", "intent-foreign",
                "idem-claim-foreign", "worker-1", "fence", "FILLED",
                NOW.isoformat(), NOW.isoformat(), NOW.isoformat(),
            ),
        )

    tickets, comments = load_owned_position_identity(
        db_path, account_fingerprint=(adapter.journal_fingerprint(), adapter.fingerprint()),
    )
    assert 5001 in tickets
    assert 5002 not in tickets
    assert any("intent-own" in c for c in comments)
    assert all("intent-foreign" not in c for c in comments)
