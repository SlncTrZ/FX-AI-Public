"""Legacy Grid basket identity and reconciliation ledger.

Adaptive Grid DCA was hard-retired on 2026-11-24. Production entry adapters
and new-basket callers were removed. Keep existing tables, frozen ownership,
valuation and closure/recovery behavior for historical and outstanding exposure.
Legacy construction methods also support migration/isolated fixture seeding;
none grants permission to create a live Grid order. Do not drop or reassign rows.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import sqlite3
import hashlib
import json
from datetime import datetime, timezone


BASKET_LOSS_FRACTION = Decimal('0.15')
MAX_BASKET_ORDERS = 20


@dataclass(frozen=True)
class GridBasket:
    basket_id: str
    cohort: str
    symbol: str
    opening_equity: Decimal
    instance_id: str | None = None
    max_orders: int = MAX_BASKET_ORDERS
    loss_fraction: Decimal = BASKET_LOSS_FRACTION
    config_fingerprint: str | None = None

    @property
    def loss_budget(self) -> Decimal:
        return self.opening_equity * self.loss_fraction


class GridBasketLedger:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        with self._connect() as con:
            con.executescript('''
                CREATE TABLE IF NOT EXISTS grid_baskets_v1 (
                    basket_id TEXT PRIMARY KEY,
                    cohort TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    opening_equity TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS grid_reservations_v1 (
                    candidate_id TEXT PRIMARY KEY,
                    basket_id TEXT NOT NULL REFERENCES grid_baskets_v1(basket_id)
                );
                CREATE INDEX IF NOT EXISTS idx_grid_reservation_basket
                    ON grid_reservations_v1(basket_id);
                CREATE TABLE IF NOT EXISTS grid_basket_lifecycle_v1 (
                    basket_id TEXT PRIMARY KEY REFERENCES grid_baskets_v1(basket_id),
                    state TEXT NOT NULL CHECK(state IN ('CLOSING','CLOSED'))
                );
                CREATE TABLE IF NOT EXISTS grid_basket_valuation_v1 (
                    basket_id TEXT PRIMARY KEY REFERENCES grid_baskets_v1(basket_id),
                    status TEXT NOT NULL CHECK(status IN ('OPEN','UNKNOWN')),
                    net TEXT
                );
                CREATE TABLE IF NOT EXISTS grid_resolved_reservations_v1 (
                    candidate_id TEXT PRIMARY KEY REFERENCES grid_reservations_v1(candidate_id)
                );
            ''')

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=3)
        con.execute('PRAGMA foreign_keys=ON')
        return con

    @staticmethod
    def _policy_hash(payload: dict) -> str:
        return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",", ":")).encode()).hexdigest()

    def _read_policy(self, con, basket_id: str) -> dict | None:
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grid_basket_policies_v1'").fetchone() is None:
            return None
        rows = con.execute("SELECT policy_json,policy_fingerprint FROM grid_basket_policies_v1 "
                           "WHERE basket_id=? AND policy_version='runtime-instance-v1'", (basket_id,)).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("GRID_POLICY_AMBIGUOUS")
        payload = json.loads(rows[0][0])
        if not isinstance(payload, dict) or self._policy_hash(payload) != rows[0][1]:
            raise ValueError("GRID_POLICY_FINGERPRINT_MISMATCH")
        return payload

    def _basket(self, con, row) -> GridBasket:
        policy = self._read_policy(con, row[0])
        if policy is None:
            return GridBasket(row[0],row[1],row[2],Decimal(row[3]))
        return GridBasket(row[0],row[1],row[2],Decimal(row[3]),policy["instance_id"],
                          int(policy["max_orders"]),Decimal(policy["loss_fraction"]),policy["config_fingerprint"])

    def _active_rows(self, con, cohort: str, symbol: str, instance_id: str | None):
        rows = con.execute('SELECT b.* FROM grid_baskets_v1 b LEFT JOIN '
                           'grid_basket_lifecycle_v1 l ON l.basket_id=b.basket_id '
                           "WHERE b.cohort=? AND b.symbol=? AND COALESCE(l.state,'OPEN')!='CLOSED'",
                           (cohort,symbol)).fetchall()
        if instance_id is not None:
            selected=[]
            for row in rows:
                policy=self._read_policy(con,row[0])
                if policy is None:
                    raise ValueError("LEGACY_GRID_BASKET_REQUIRES_DRAIN")
                if policy["instance_id"]==instance_id:
                    selected.append(row)
            rows=selected
        if len(rows)>1:
            raise ValueError("GRID_BASKET_IDENTITY_AMBIGUOUS")
        return rows

    def unresolved_count(self, basket_id: str) -> int:
        with self._connect() as con:
            return con.execute("SELECT count(*) FROM grid_reservations_v1 r WHERE basket_id=? "
                               "AND NOT EXISTS(SELECT 1 FROM grid_resolved_reservations_v1 x WHERE x.candidate_id=r.candidate_id)",
                               (basket_id,)).fetchone()[0]

    def open_basket(self, basket_id: str, cohort: str, symbol: str,
                    opening_equity: Decimal) -> GridBasket:
        if not basket_id or not cohort or not symbol:
            raise ValueError('BASKET_IDENTITY_REQUIRED')
        if not opening_equity.is_finite() or opening_equity <= 0:
            raise ValueError('INVALID_OPENING_EQUITY')
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute('INSERT OR IGNORE INTO grid_baskets_v1 VALUES(?,?,?,?)',
                        (basket_id, cohort, symbol, str(opening_equity)))
            row = con.execute('SELECT * FROM grid_baskets_v1 WHERE basket_id=?',
                              (basket_id,)).fetchone()
            if row[1:3] != (cohort, symbol):
                raise ValueError('BASKET_IDENTITY_MISMATCH')
            return GridBasket(row[0], row[1], row[2], Decimal(row[3]))

    def reserve_candidate(self, cohort: str, symbol: str, candidate_id: str,
                          opening_equity: Decimal, *, instance_id: str | None = None,
                          max_orders: int = MAX_BASKET_ORDERS,
                          loss_fraction: Decimal = BASKET_LOSS_FRACTION,
                          config_fingerprint: str | None = None, seed_atr: Decimal | None = None,
                          side: str | None = None, timeframe: str | None = None,
                          now_utc: datetime | None = None) -> GridBasket | None:
        """Reserve by account/symbol/instance under a frozen, verified v17 policy."""
        if not cohort or not symbol or not candidate_id:
            raise ValueError("BASKET_IDENTITY_REQUIRED")
        if not opening_equity.is_finite() or opening_equity <= 0:
            raise ValueError("INVALID_OPENING_EQUITY")
        if type(max_orders) is not int or not 1 <= max_orders <= 50:
            raise ValueError("INVALID_GRID_ORDER_QUOTA")
        if not loss_fraction.is_finite() or not Decimal(0) < loss_fraction <= Decimal(1):
            raise ValueError("INVALID_GRID_LOSS_FRACTION")
        policy=None
        if instance_id is not None:
            if not isinstance(instance_id,str) or not instance_id.strip() or not config_fingerprint:
                raise ValueError("GRID_POLICY_IDENTITY_REQUIRED")
            policy={"instance_id":instance_id,"max_orders":max_orders,
                    "loss_fraction":str(loss_fraction),"config_fingerprint":config_fingerprint}
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            rows=self._active_rows(con,cohort,symbol,instance_id)
            if rows:
                basket=self._basket(con,rows[0])
                if policy is not None and self._read_policy(con,basket.basket_id)!=policy:
                    raise ValueError("GRID_POLICY_CHANGED_DRAIN_REQUIRED")
            else:
                if policy is not None:
                    if (seed_atr is None or not seed_atr.is_finite() or seed_atr <= 0 or side not in {"BUY","SELL"}
                            or not timeframe or now_utc is None or now_utc.tzinfo is None):
                        raise ValueError("GRID_SEED_EVIDENCE_REQUIRED")
                basket_id="grid-"+hashlib.sha256(f"{cohort}|{symbol}|{instance_id}|{candidate_id}".encode()).hexdigest()
                con.execute("INSERT INTO grid_baskets_v1 VALUES(?,?,?,?)",(basket_id,cohort,symbol,str(opening_equity)))
                if policy is not None:
                    stamp=now_utc.astimezone(timezone.utc).isoformat()
                    con.execute("INSERT INTO grid_basket_policies_v1("
                        "policy_id,basket_id,policy_version,policy_fingerprint,seed_candidate_id,side,seed_atr,"
                        "atr_timeframe,atr_asof_utc,policy_status,policy_json,created_at_utc,updated_at_utc) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", ("runtime-"+basket_id,basket_id,"runtime-instance-v1",
                        self._policy_hash(policy),candidate_id,side,float(seed_atr),timeframe,stamp,"ACTIVE",
                        json.dumps(policy,sort_keys=True),stamp,stamp))
                row=con.execute("SELECT * FROM grid_baskets_v1 WHERE basket_id=?",(basket_id,)).fetchone()
                basket=self._basket(con,row)
            if con.execute("SELECT 1 FROM grid_basket_lifecycle_v1 WHERE basket_id=?",(basket.basket_id,)).fetchone():
                return None
            if con.execute("SELECT 1 FROM grid_basket_valuation_v1 WHERE basket_id=? AND status='UNKNOWN'",(basket.basket_id,)).fetchone():
                return None
            existing=con.execute("SELECT basket_id FROM grid_reservations_v1 WHERE candidate_id=?",(candidate_id,)).fetchone()
            if existing:
                if existing[0]!=basket.basket_id:
                    raise ValueError("CANDIDATE_BASKET_MISMATCH")
                return basket
            count=con.execute("SELECT count(*) FROM grid_reservations_v1 r WHERE basket_id=? "
                "AND NOT EXISTS(SELECT 1 FROM grid_resolved_reservations_v1 x WHERE x.candidate_id=r.candidate_id)",
                (basket.basket_id,)).fetchone()[0]
            if count>=basket.max_orders:
                return None
            con.execute("INSERT INTO grid_reservations_v1 VALUES(?,?)",(candidate_id,basket.basket_id))
            return basket

    def basket_for_candidate(self, candidate_id: str) -> GridBasket | None:
        with self._connect() as con:
            row = con.execute('SELECT b.* FROM grid_baskets_v1 b JOIN grid_reservations_v1 r '
                              'ON r.basket_id=b.basket_id WHERE r.candidate_id=?',
                              (candidate_id,)).fetchone()
            return self._basket(con,row) if row else None

    def active_basket(self, cohort: str, symbol: str, *, instance_id: str | None = None) -> GridBasket | None:
        with self._connect() as con:
            rows=self._active_rows(con,cohort,symbol,instance_id)
            return self._basket(con,rows[0]) if rows else None

    def admission_open(self, basket_id: str) -> bool:
        with self._connect() as con:
            return (con.execute('SELECT 1 FROM grid_basket_lifecycle_v1 WHERE basket_id=?',
                                (basket_id,)).fetchone() is None
                    and con.execute("SELECT 1 FROM grid_basket_valuation_v1 WHERE basket_id=? AND status='UNKNOWN'",
                                    (basket_id,)).fetchone() is None)

    def reserve(self, basket_id: str, candidate_id: str) -> bool:
        if not candidate_id:
            raise ValueError('CANDIDATE_ID_REQUIRED')
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            if con.execute('SELECT 1 FROM grid_baskets_v1 WHERE basket_id=?',
                           (basket_id,)).fetchone() is None:
                raise ValueError('BASKET_NOT_FOUND')
            existing = con.execute('SELECT basket_id FROM grid_reservations_v1 WHERE candidate_id=?',
                                   (candidate_id,)).fetchone()
            if existing:
                if existing[0] != basket_id:
                    raise ValueError('CANDIDATE_BASKET_MISMATCH')
                return True
            if con.execute('SELECT 1 FROM grid_basket_lifecycle_v1 WHERE basket_id=?',
                           (basket_id,)).fetchone():
                return False
            valuation = con.execute('SELECT status FROM grid_basket_valuation_v1 WHERE basket_id=?',
                                    (basket_id,)).fetchone()
            if valuation and valuation[0] == 'UNKNOWN':
                return False
            count = con.execute('SELECT count(*) FROM grid_reservations_v1 WHERE basket_id=?',
                                (basket_id,)).fetchone()[0]
            count -= con.execute('SELECT count(*) FROM grid_resolved_reservations_v1 x JOIN '
                                 'grid_reservations_v1 r ON r.candidate_id=x.candidate_id WHERE r.basket_id=?',
                                 (basket_id,)).fetchone()[0]
            policy = self._read_policy(con,basket_id)
            if count >= (int(policy["max_orders"]) if policy is not None else MAX_BASKET_ORDERS):
                return False
            con.execute('INSERT INTO grid_reservations_v1 VALUES(?,?)', (candidate_id, basket_id))
            return True

    def request_close(self, basket_id: str) -> None:
        """Persist an admission fence; does not send broker close requests."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            if con.execute('SELECT 1 FROM grid_baskets_v1 WHERE basket_id=?',
                           (basket_id,)).fetchone() is None:
                raise ValueError('BASKET_NOT_FOUND')
            con.execute("INSERT OR IGNORE INTO grid_basket_lifecycle_v1 VALUES(?,'CLOSING')",
                        (basket_id,))

    def assess_loss(self, basket_id: str, *, realized: Decimal | None,
                    floating: Decimal | None, costs: Decimal | None, fresh: bool) -> str:
        """Persist measured signed PnL; unknown inputs never become zero."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT opening_equity FROM grid_baskets_v1 WHERE basket_id=?',
                              (basket_id,)).fetchone()
            if row is None:
                raise ValueError('BASKET_NOT_FOUND')
            lifecycle = con.execute('SELECT state FROM grid_basket_lifecycle_v1 WHERE basket_id=?',
                                    (basket_id,)).fetchone()
            if lifecycle:
                return lifecycle[0]
            values = (realized, floating, costs)
            valid = fresh and all(isinstance(v, Decimal) and v.is_finite() for v in values)
            net = sum((v for v in values if v is not None), Decimal('0')) if valid else None
            status = 'OPEN' if valid else 'UNKNOWN'
            con.execute('INSERT OR REPLACE INTO grid_basket_valuation_v1 VALUES(?,?,?)',
                        (basket_id, status, str(net) if net is not None else None))
            policy = self._read_policy(con,basket_id)
            loss_fraction = Decimal(policy["loss_fraction"]) if policy is not None else BASKET_LOSS_FRACTION
            if net is not None and net <= -Decimal(row[0]) * loss_fraction:
                con.execute("INSERT INTO grid_basket_lifecycle_v1 VALUES(?,'CLOSING')", (basket_id,))
                return 'CLOSING'
            return status

    def resolve_unadmitted_candidate(self, candidate_id: str, *, cohort: str) -> bool:
        """Compensate a rejected admission only when no intent/exposure can exist."""
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            required = {"risk_reservations_v1", "order_intents_v1", "execution_claims_v1"}
            present = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required.issubset(present):
                return False  # Missing ownership evidence is never proof of an unsent order.
            row=con.execute("SELECT r.basket_id FROM grid_reservations_v1 r JOIN grid_baskets_v1 b "
                "ON b.basket_id=r.basket_id WHERE r.candidate_id=? AND b.cohort=?",(candidate_id,cohort)).fetchone()
            if row is None:
                return False
            if con.execute("SELECT 1 FROM risk_reservations_v1 WHERE candidate_id=? AND account_fingerprint=? "
                           "AND state IN ('PENDING','INFLIGHT','OPEN')",(candidate_id,cohort)).fetchone():
                return False
            if con.execute("SELECT 1 FROM order_intents_v1 WHERE candidate_id=? "
                           "AND state NOT IN ('REJECTED','CANCELLED','CLOSED')",(candidate_id,)).fetchone():
                return False
            if con.execute("SELECT 1 FROM execution_claims_v1 WHERE candidate_id=? AND account_fingerprint=? "
                           "AND state NOT IN ('REJECTED','CANCELLED','CLOSED','RELEASED')",(candidate_id,cohort)).fetchone():
                return False
            con.execute("INSERT OR IGNORE INTO grid_resolved_reservations_v1 VALUES(?)",(candidate_id,))
            basket_id=row[0]
            pending=con.execute("SELECT 1 FROM grid_reservations_v1 r WHERE basket_id=? AND NOT EXISTS "
                "(SELECT 1 FROM grid_resolved_reservations_v1 x WHERE x.candidate_id=r.candidate_id)",(basket_id,)).fetchone()
            if pending is None:
                con.execute("INSERT INTO grid_basket_lifecycle_v1 VALUES(?,'CLOSED') "
                            "ON CONFLICT(basket_id) DO UPDATE SET state='CLOSED'",(basket_id,))
                con.execute("UPDATE grid_basket_policies_v1 SET policy_status='CLOSED' WHERE basket_id=?",(basket_id,))
            return True

    def recover_expired_provisional(self, cohort: str, *, now_utc: datetime) -> tuple[str, ...]:
        """Recover only expired, policy-bound candidates with no dispatch identity.

        This is not TTL release of INFLIGHT/UNKNOWN. Normal broker-owned exposure
        remains the responsibility of execution recovery and broker readback.
        """
        if now_utc.tzinfo is None or not cohort:
            raise ValueError("GRID_RECOVERY_IDENTITY_REQUIRED")
        with self._connect() as con:
            required={"risk_reservations_v1","order_intents_v1","execution_claims_v1","candidate_decisions","grid_basket_policies_v1"}
            present={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required.issubset(present):
                return ()
            rows=con.execute("SELECT r.candidate_id,c.expires_at_utc,b.basket_id "
                "FROM grid_reservations_v1 r JOIN grid_baskets_v1 b ON b.basket_id=r.basket_id "
                "JOIN candidate_decisions c ON c.candidate_id=r.candidate_id "
                "WHERE b.cohort=? AND NOT EXISTS(SELECT 1 FROM grid_resolved_reservations_v1 x WHERE x.candidate_id=r.candidate_id) "
                "AND NOT EXISTS(SELECT 1 FROM order_intents_v1 i WHERE i.candidate_id=r.candidate_id) "
                "AND NOT EXISTS(SELECT 1 FROM execution_claims_v1 q WHERE q.candidate_id=r.candidate_id AND q.account_fingerprint=?)",
                (cohort,cohort)).fetchall()
            eligible=[]
            for candidate_id,expiry,basket_id in rows:
                try:
                    at=datetime.fromisoformat(expiry)
                    if at.tzinfo is not None and at<=now_utc and self._read_policy(con,basket_id) is not None:
                        eligible.append(candidate_id)
                except (TypeError,ValueError):
                    continue
        # resolve_unadmitted_candidate repeats ownership/exposure checks under
        # BEGIN IMMEDIATE so the discovery query cannot authorize a stale release.
        return tuple(cid for cid in eligible if self.resolve_unadmitted_candidate(cid,cohort=cohort))

    def portfolio_ownership(self, cohort: str) -> dict:
        """Attribute only unique journal-owned broker tickets within this account."""
        result={}; ambiguous=set()
        with self._connect() as con:
            rows=con.execute("SELECT i.broker_position_ticket,i.broker_order_ticket,i.symbol,r.basket_id "
                "FROM order_intents_v1 i JOIN grid_reservations_v1 r ON r.candidate_id=i.candidate_id "
                "JOIN grid_baskets_v1 b ON b.basket_id=r.basket_id WHERE b.cohort=? "
                "AND i.state NOT IN ('REJECTED','CANCELLED','CLOSED')",(cohort,)).fetchall()
            for position,order,symbol,basket_id in rows:
                policy=self._read_policy(con,basket_id)
                if policy is None:
                    continue
                info={"basket_id":basket_id,"strategy_id":"adaptive_grid_dca","instance_id":policy["instance_id"]}
                for kind,ticket in (("position",position),("order",order)):
                    if ticket is None:
                        continue
                    key=(kind,int(ticket),symbol)
                    if key in result and result[key]!=info:
                        ambiguous.add(key)
                    result[key]=info
        return {key:value for key,value in result.items() if key not in ambiguous}

    def reconcile_reservations(self, basket_id: str) -> None:
        """Release terminal quota without deleting candidate provenance."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute("INSERT OR IGNORE INTO grid_resolved_reservations_v1 SELECT r.candidate_id "
                        "FROM grid_reservations_v1 r WHERE r.basket_id=? AND EXISTS "
                        "(SELECT 1 FROM order_intents_v1 i WHERE i.candidate_id=r.candidate_id) "
                        "AND NOT EXISTS (SELECT 1 FROM order_intents_v1 i WHERE "
                        "i.candidate_id=r.candidate_id AND i.state NOT IN ('REJECTED','CANCELLED','CLOSED'))",
                        (basket_id,))

    def mark_closed(self, basket_id: str) -> None:
        """Refuse closure while any reservation remains unresolved."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            if con.execute('SELECT 1 FROM grid_reservations_v1 WHERE basket_id=? '
                           'AND candidate_id NOT IN (SELECT candidate_id FROM grid_resolved_reservations_v1)',
                           (basket_id,)).fetchone():
                raise ValueError('BASKET_EXPOSURE_UNRESOLVED')
            row = con.execute('SELECT state FROM grid_basket_lifecycle_v1 WHERE basket_id=?',
                              (basket_id,)).fetchone()
            if row is None:
                if not con.execute('SELECT 1 FROM grid_reservations_v1 WHERE basket_id=?',
                                   (basket_id,)).fetchone():
                    raise ValueError('BASKET_CLOSE_NOT_REQUESTED')
                con.execute("INSERT INTO grid_basket_lifecycle_v1 VALUES(?,'CLOSED')", (basket_id,))
            con.execute("UPDATE grid_basket_lifecycle_v1 SET state='CLOSED' WHERE basket_id=?",
                        (basket_id,))
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grid_basket_policies_v1'").fetchone():
                con.execute("UPDATE grid_basket_policies_v1 SET policy_status='CLOSED' WHERE basket_id=?",(basket_id,))
