from __future__ import annotations

import random
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from forex_ai.journal.db import session, utc_now
from forex_ai.advisory.provider import BudgetPolicy, BudgetState

UTC = timezone.utc


@dataclass(frozen=True)
class SQLiteDailyBudgetStore:
    db_path: Path
    provider_id: str
    model_id: str
    config_fingerprint: str

    def _key(self, now_utc: datetime) -> str:
        return now_utc.astimezone(UTC).date().isoformat()

    def load(self, *, now_utc: datetime) -> BudgetState:
        with session(self.db_path) as con:
            row = con.execute(
                """SELECT calls,tokens,cost FROM advisory_budget_v1
                   WHERE budget_date_utc=? AND provider_id=? AND model_id=? AND config_fingerprint=?""",
                (self._key(now_utc), self.provider_id, self.model_id, self.config_fingerprint),
            ).fetchone()
        if row is None:
            return BudgetState()
        return BudgetState(calls=int(row[0]), tokens=int(row[1]), cost=float(row[2]))

    def save(self, state: BudgetState, *, now_utc: datetime) -> None:
        with session(self.db_path) as con:
            con.execute(
                """INSERT INTO advisory_budget_v1(
                       budget_date_utc,provider_id,model_id,config_fingerprint,calls,tokens,cost,updated_at_utc
                   ) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(budget_date_utc,provider_id,model_id,config_fingerprint) DO UPDATE SET
                       calls=excluded.calls,tokens=excluded.tokens,cost=excluded.cost,updated_at_utc=excluded.updated_at_utc""",
                (
                    self._key(now_utc), self.provider_id, self.model_id, self.config_fingerprint,
                    state.calls, state.tokens, state.cost, utc_now(),
                ),
            )

    # --- F07 atomic claim (W12) -------------------------------------------------
    # Admission + consume must happen inside ONE BEGIN IMMEDIATE transaction.
    # The old load() -> can_consume() -> provider.review() -> consume() -> save()
    # flow is check-then-act across separate connections: two runtimes sharing
    # this DB could both pass the check and both call the provider while only
    # one call was persisted. Same pattern as trade-risk reservations
    # (risk/reservations.py _run_immediate): BEGIN IMMEDIATE + retry on lock.
    _CLAIM_TIMEOUT_SECONDS = 10.0

    def _run_immediate(self, fn):
        deadline = time.monotonic() + self._CLAIM_TIMEOUT_SECONDS
        while True:
            try:
                with session(self.db_path) as con:
                    con.execute("BEGIN IMMEDIATE")
                    try:
                        return fn(con)
                    except BaseException:
                        if con.in_transaction:
                            con.execute("ROLLBACK")
                        raise
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                    time.sleep(0.005 + random.uniform(0.0, 0.015))
                    continue
                raise

    def _current(self, con, key: str) -> BudgetState:
        row = con.execute(
            """SELECT calls,tokens,cost FROM advisory_budget_v1
               WHERE budget_date_utc=? AND provider_id=? AND model_id=? AND config_fingerprint=?""",
            (key, self.provider_id, self.model_id, self.config_fingerprint),
        ).fetchone()
        if row is None:
            return BudgetState()
        return BudgetState(calls=int(row[0]), tokens=int(row[1]), cost=float(row[2]))

    def try_claim(
        self, policy: BudgetPolicy, *, calls: int, tokens: int, cost: float, now_utc: datetime
    ) -> BudgetState | None:
        """Atomically reserve budget for one provider call.

        The quota check and the increment run inside a single BEGIN IMMEDIATE
        transaction, so at most one of two concurrent runtimes can claim the
        last call. Returns the post-claim state, or None when the policy
        would be exceeded (caller must not call the provider). No schema
        change: the existing advisory_budget_v1 row (upserted on first claim)
        is the claim record.
        """
        key = self._key(now_utc)

        def _claim(con):
            current = self._current(con, key)
            if not current.can_consume(policy, calls=calls, tokens=tokens, cost=cost):
                return None
            con.execute(
                """INSERT INTO advisory_budget_v1(
                       budget_date_utc,provider_id,model_id,config_fingerprint,calls,tokens,cost,updated_at_utc
                   ) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(budget_date_utc,provider_id,model_id,config_fingerprint) DO UPDATE SET
                       calls=advisory_budget_v1.calls+excluded.calls,
                       tokens=advisory_budget_v1.tokens+excluded.tokens,
                       cost=advisory_budget_v1.cost+excluded.cost,
                       updated_at_utc=excluded.updated_at_utc""",
                (key, self.provider_id, self.model_id, self.config_fingerprint, calls, tokens, cost, utc_now()),
            )
            return BudgetState(
                calls=current.calls + calls, tokens=current.tokens + tokens, cost=current.cost + cost
            )

        return self._run_immediate(_claim)

    def adjust(
        self, *, calls: int = 0, tokens: int = 0, cost: float = 0.0, now_utc: datetime
    ) -> BudgetState:
        """Atomically apply a signed delta to the persisted budget.

        Used to settle the actual provider cost after a claim
        (delta = actual - estimated) and to release a claim when the provider
        call fails (delta = -claimed). Deltas are clamped at zero so a
        release can never drive persisted counters negative.
        """
        key = self._key(now_utc)

        def _adjust(con):
            current = self._current(con, key)
            new_state = BudgetState(
                calls=max(0, current.calls + calls),
                tokens=max(0, current.tokens + tokens),
                cost=max(0.0, current.cost + cost),
            )
            con.execute(
                """INSERT INTO advisory_budget_v1(
                       budget_date_utc,provider_id,model_id,config_fingerprint,calls,tokens,cost,updated_at_utc
                   ) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(budget_date_utc,provider_id,model_id,config_fingerprint) DO UPDATE SET
                       calls=excluded.calls,tokens=excluded.tokens,cost=excluded.cost,updated_at_utc=excluded.updated_at_utc""",
                (
                    key, self.provider_id, self.model_id, self.config_fingerprint,
                    new_state.calls, new_state.tokens, new_state.cost, utc_now(),
                ),
            )
            return new_state

        return self._run_immediate(_adjust)
