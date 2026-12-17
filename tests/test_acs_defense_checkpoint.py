"""ACS offline defense restore and atomic paired checkpoint tests.
Wing: risk | Topic: acs_defense_checkpoint | Updated: 2026-12-17 17:55
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

import pytest

from forex_ai.risk.acs_checkpoint import (
    DefenseCheckpoint,
    load_defense_checkpoint,
    load_memory,
    save_defense_checkpoint,
    save_memory,
)
from forex_ai.risk.acs_competence import NetObservation
from forex_ai.risk.acs_defense import (
    HOLD,
    MIN_RECOVERY_CONFIRMATIONS,
    NORMAL,
    RECOVERY,
    RECOVERY_STEP,
    DefenseState,
)
from forex_ai.risk.acs_memory import CapitalMemory
from forex_ai.risk.acs_portfolio import (
    CapitalRules,
    Opportunity,
    propose_portfolio,
)

BASE = datetime(2026, 12, 17, 7, 0, tzinfo=UTC)
ACCOUNT = "acct-cold"
POLICY = "acs-policy-v1"


def _db(path):
    return closing(sqlite3.connect(path))


def _mem(account=ACCOUNT):
    return CapitalMemory.start(account=account, currency="USD", equity=D(1000), at=BASE)


def _rules():
    return CapitalRules(
        small_limit=D(2000),
        growth_fraction=D("0.02"),
        survival_fraction=D("0.01"),
        defense_at=D("0.20"),
        recover_below=D("0.08"),
        curve="power",
        min_cycles=2,
        min_clusters=4,
        expiry=timedelta(days=30),
    )


def _evidence(scope=f"{ACCOUNT}:strat"):
    return tuple(
        NetObservation(scope, f"cluster-{i}", BASE - timedelta(days=i + 1), D(1))
        for i in range(8)
    )


def _opportunities(account=ACCOUNT, *, min_loss=D("0.01")):
    scope = f"{account}:strat"
    return (
        Opportunity(
            "gold-good", scope, "gold", D(2), D(50), D(30), min_loss, _evidence(scope)
        ),
        Opportunity(
            "gold-big", scope, "gold", D(1), D(50), D(30), D(50), _evidence(scope)
        ),
    )


def _report(
    memory,
    defense,
    *,
    event_id,
    confirmations=0,
    inception_at: datetime | None = BASE - timedelta(days=1),
    min_loss=D("0.01"),
):
    return propose_portfolio(
        memory=memory,
        history=(),
        opportunities=_opportunities(memory.account, min_loss=min_loss),
        rules=_rules(),
        defense=defense,
        inception_at=inception_at,
        event_id=event_id,
        available=D(50),
        slots=2,
        group_caps={"gold": D(30)},
        recovery_confirmations=confirmations,
    )


@pytest.mark.parametrize('factor', ['1', '0.75'])
def test_checkpoint_requires_observed_defense(factor):
    memory = _obs(_mem(), at=BASE + timedelta(minutes=1), equity=D(500), event_id='loss')
    state = DefenseState(state=NORMAL if factor == '1' else RECOVERY, factor=D(factor))
    with pytest.raises(ValueError, match='ACS_DEFENSE_INCONSISTENT|ACS_CHECKPOINT_UNOBSERVED'):
        DefenseCheckpoint(memory, state, POLICY, 1)


def _obs(memory, *, at, equity, event_id):
    return memory.observe(
        account=memory.account,
        currency=memory.currency,
        equity=equity,
        at=at,
        flow=D(0),
        event_id=event_id,
    )


def test_cold_start_portfolio_minimum_lot_and_pair_roundtrip(tmp_path):
    path = tmp_path / "acs.db"
    memory = _mem()
    report = _report(memory, DefenseState(), event_id="cold-1")
    assert report.activation_allowed is False
    assert report.defense.state == NORMAL
    assert report.defense.factor == D(1)
    assert report.budgets["gold-good"] > D("0.01")
    assert report.budgets["gold-big"] == 0
    assert "MIN_LOT_EXCEEDS_BUDGET" in report.reasons["gold-big"]

    with _db(path) as db, db:
        save_defense_checkpoint(
            db,
            memory=memory,
            defense=report.defense,
            policy=POLICY,
            revision=1,
            previous=None,
        )
        save_memory(db, memory, previous=None)

    with _db(path) as db, db:
        loaded = load_defense_checkpoint(
            db,
            account=ACCOUNT,
            currency="USD",
            policy=POLICY,
            expected_revision=1,
        )
        assert loaded is not None and loaded == DefenseCheckpoint(
            memory, report.defense, POLICY, 1
        )
        assert loaded.account == ACCOUNT and loaded.currency == "USD"
        assert loaded.at == BASE
        assert load_memory(db, account=ACCOUNT, currency="USD") == memory

    with _db(path) as db:
        assert (
            load_defense_checkpoint(db, account="other", currency="USD", policy=POLICY)
            is None
        )


def test_missing_evidence_fails_closed_to_hold_with_zero_budget(tmp_path):
    path = tmp_path / "acs.db"
    memory = _mem()
    report = _report(memory, DefenseState(), event_id="unknown-1", inception_at=None)
    assert report.activation_allowed is False
    assert report.defense.state == HOLD
    assert report.defense.factor == 0
    assert all(value == 0 for value in report.budgets.values())
    assert "UNVERIFIED" in report.reasons["gold-good"]

    with _db(path) as db, db:
        save_defense_checkpoint(
            db,
            memory=memory,
            defense=report.defense,
            policy=POLICY,
            revision=1,
            previous=None,
        )
    with _db(path) as db:
        loaded = load_defense_checkpoint(
            db, account=ACCOUNT, currency="USD", policy=POLICY, expected_revision=1
        )
    assert loaded is not None and loaded.defense.state == HOLD
    assert loaded.defense.factor == 0


def test_hold_and_gradual_recovery_survive_restarts_without_warm_activation(tmp_path):
    path = tmp_path / "acs.db"
    mem0 = _mem()
    report0 = _report(mem0, DefenseState(), event_id="cold-1")
    cp = DefenseCheckpoint(mem0, report0.defense, POLICY, 1)
    with _db(path) as db, db:
        save_defense_checkpoint(
            db,
            memory=cp.memory,
            defense=cp.defense,
            policy=POLICY,
            revision=1,
            previous=None,
        )

    mem1 = _obs(
        mem0, at=BASE + timedelta(minutes=1), equity=D(750), event_id="breach-obs"
    )
    breach = _report(mem1, cp.defense, event_id="breach-tick")
    assert breach.defense.state == HOLD and breach.defense.factor == 0
    assert breach.activation_allowed is False
    assert all(value == 0 for value in breach.budgets.values())
    cp2 = DefenseCheckpoint(mem1, breach.defense, POLICY, 2)
    with _db(path) as db, db:
        save_defense_checkpoint(
            db,
            memory=cp2.memory,
            defense=cp2.defense,
            policy=POLICY,
            revision=2,
            previous=cp,
        )

    # Restart: HOLD persists and a stale writer cannot reset to cold NORMAL rev 1.
    with _db(path) as db, db:
        loaded = load_defense_checkpoint(
            db, account=ACCOUNT, currency="USD", policy=POLICY, expected_revision=2
        )
        assert loaded is not None and loaded == cp2 and loaded.defense.state == HOLD
        with pytest.raises(ValueError, match="ACS_STALE_CHECKPOINT"):
            save_defense_checkpoint(
                db,
                memory=cp.memory,
                defense=cp.defense,
                policy=POLICY,
                revision=1,
                previous=None,
            )
        with pytest.raises(ValueError, match="ACS_STALE_CHECKPOINT"):
            save_defense_checkpoint(
                db,
                memory=cp2.memory,
                defense=cp2.defense,
                policy=POLICY,
                revision=2,
                previous=cp,
            )

    # One unconfirmed recovery observation pauses in HOLD across another restart.
    pause_mem = _obs(
        loaded.memory,
        at=BASE + timedelta(minutes=2),
        equity=D(950),
        event_id="pause-obs",
    )
    pause = _report(pause_mem, loaded.defense, event_id="pause-tick", confirmations=1)
    assert pause.defense.state == HOLD and pause.defense.factor == 0
    assert all(value == 0 for value in pause.budgets.values())
    cp_pause = DefenseCheckpoint(pause_mem, pause.defense, POLICY, 3)
    with _db(path) as db, db:
        with pytest.raises(ValueError, match='ACS_CHECKPOINT_TRANSITION'):
            save_defense_checkpoint(
                db, memory=pause_mem, defense=replace(pause.defense, state=NORMAL, factor=D(1)),
                policy=POLICY, revision=3, previous=loaded,
            )
        save_defense_checkpoint(
            db,
            memory=cp_pause.memory,
            defense=cp_pause.defense,
            policy=POLICY,
            revision=3,
            previous=loaded,
        )

    previous = cp_pause
    for step in range(1, 5):
        with _db(path) as db:
            restored = load_defense_checkpoint(
                db,
                account=ACCOUNT,
                currency="USD",
                policy=POLICY,
                expected_revision=previous.revision,
            )
        assert restored is not None and restored == previous
        next_mem = _obs(
            restored.memory,
            at=BASE + timedelta(minutes=2 + step),
            equity=D(950),
            event_id=f"recover-obs-{step}",
        )
        result = _report(
            next_mem,
            restored.defense,
            event_id=f"recover-tick-{step}",
            confirmations=MIN_RECOVERY_CONFIRMATIONS,
        )
        assert result.activation_allowed is False
        assert result.defense.factor <= D(1)
        if step < 4:
            assert result.defense.state == RECOVERY
            assert result.defense.factor == RECOVERY_STEP * step
        else:
            assert result.defense.state == NORMAL
            assert result.defense.factor == D(1)
        current = DefenseCheckpoint(
            next_mem, result.defense, POLICY, previous.revision + 1
        )
        with _db(path) as db, db:
            save_defense_checkpoint(
                db,
                memory=current.memory,
                defense=current.defense,
                policy=POLICY,
                revision=current.revision,
                previous=restored,
            )
        with _db(path) as db:
            assert (
                load_defense_checkpoint(
                    db,
                    account=ACCOUNT,
                    currency="USD",
                    policy=POLICY,
                    expected_revision=current.revision,
                )
                == current
            )
            with pytest.raises(ValueError, match="ACS_STALE_CHECKPOINT"):
                load_defense_checkpoint(
                    db,
                    account=ACCOUNT,
                    currency="USD",
                    policy=POLICY,
                    expected_revision=previous.revision,
                )
        previous = current


def test_defense_restore_is_validated_and_bound():
    memory = _mem()
    state = _report(memory, DefenseState(), event_id="cold-1").defense
    binding = {
        "account": ACCOUNT,
        "currency": "USD",
        "revision": 1,
        "policy": POLICY,
        "at": BASE,
    }
    payload = state.serialize(**binding)
    assert DefenseState.restore(payload, **binding) == state
    assert DefenseState.restore(json.dumps(payload), **binding) == state

    for key, value in (
        ("account", "other"),
        ("currency", "EUR"),
        ("revision", 2),
        ("policy", "other-policy"),
        ("at", BASE + timedelta(seconds=1)),
    ):
        with pytest.raises(ValueError, match="ACS_DEFENSE_SCOPE"):
            DefenseState.restore(payload, **{**binding, key: value})
    with pytest.raises(ValueError, match="ACS_DEFENSE_SCOPE"):
        state.serialize(**{**binding, "at": BASE + timedelta(seconds=1)})

    mutations = [
        lambda d: d.update(state=HOLD, factor="0.25"),
        lambda d: d.update(state=NORMAL, factor="0.5"),
        lambda d: d.update(state=RECOVERY, factor="1"),
        lambda d: d.update(seen_event_ids=["cold-1", "cold-1"]),
        lambda d: d.update(last_event_id="other-event"),
        lambda d: d.update(last_signature=["0.20", "0.20", "0.08", 2, True]),
        lambda d: d.update(last_signature=["0.01", "0.20", "0.08", 2, False]),
        lambda d: d.update(last_signature=None),
        lambda d: d.update(seen_event_ids=[]),
    ]
    for mutate in mutations:
        forged = json.loads(json.dumps(payload))
        mutate(forged)
        with pytest.raises(ValueError, match="ACS_DEFENSE_INCONSISTENT"):
            DefenseState.restore(forged, **binding)
    forged = json.loads(json.dumps(payload))
    forged["last_event_id"] = None
    with pytest.raises(ValueError, match="ACS_DEFENSE_INCONSISTENT"):
        DefenseState.restore(forged, **binding)


def test_forged_defense_and_cross_bound_memory_are_rejected(tmp_path):
    memory = _mem()
    valid = _report(memory, DefenseState(), event_id="cold-1").defense
    forged = replace(valid, state=HOLD)  # HOLD with factor 1 is impossible.
    with (
        _db(tmp_path / "forged.db") as db,
        db,
        pytest.raises(ValueError, match="ACS_DEFENSE_INCONSISTENT"),
    ):
        save_defense_checkpoint(
            db,
            memory=memory,
            defense=forged,
            policy=POLICY,
            revision=1,
            previous=None,
        )

    with _db(tmp_path / "ok.db") as db, db:
        save_defense_checkpoint(
            db,
            memory=memory,
            defense=valid,
            policy=POLICY,
            revision=1,
            previous=None,
        )
    # Pairing a defense observed at another snapshot time must fail.
    later = _mem()
    with (
        _db(tmp_path / "ok.db") as db,
        db,
        pytest.raises(ValueError, match="ACS_DEFENSE_SCOPE"),
    ):
        save_defense_checkpoint(
            db,
            memory=CapitalMemory.start(
                account=ACCOUNT,
                currency="USD",
                equity=D(900),
                at=BASE + timedelta(minutes=1),
            ),
            defense=valid,
            policy=POLICY,
            revision=2,
            previous=DefenseCheckpoint(memory, valid, POLICY, 1),
        )
    assert later == memory


def test_corrupt_tampered_scope_and_reset_restore_are_rejected(tmp_path):
    path = tmp_path / "acs.db"
    memory = _mem()
    state = _report(memory, DefenseState(), event_id="cold-1").defense
    cp = DefenseCheckpoint(memory, state, POLICY, 1)
    with _db(path) as db, db:
        save_defense_checkpoint(
            db, memory=memory, defense=state, policy=POLICY, revision=1, previous=None
        )

    with _db(path) as db:
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_SCOPE"):
            load_defense_checkpoint(
                db, account=ACCOUNT, currency="USD", policy="other-policy"
            )
        with pytest.raises(ValueError, match="ACS_STALE_CHECKPOINT"):
            load_defense_checkpoint(
                db, account=ACCOUNT, currency="USD", policy=POLICY, expected_revision=2
            )
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_POLICY"):
            save_defense_checkpoint(
                db,
                memory=memory,
                defense=state,
                policy="other-policy",
                revision=2,
                previous=cp,
            )
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_REVISION"):
            save_defense_checkpoint(
                db,
                memory=memory,
                defense=state,
                policy=POLICY,
                revision=1,
                previous=cp,
            )

    raw = None
    with _db(path) as db, db:
        raw_payload, _raw_digest = db.execute(
            "SELECT payload,digest FROM acs_pair_v1 WHERE account=? AND currency=?",
            (ACCOUNT, "USD"),
        ).fetchone()
        data = json.loads(raw_payload)
        data["defense"].update(state=HOLD, factor="0.25")
        raw = json.dumps(data, sort_keys=True, separators=(",", ":"))
        db.execute(
            "UPDATE acs_pair_v1 SET payload=?,digest=? WHERE account=? AND currency=?",
            (raw, sha256(raw.encode()).hexdigest(), ACCOUNT, "USD"),
        )
    with _db(path) as db, db:
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_CORRUPT"):
            load_defense_checkpoint(db, account=ACCOUNT, currency="USD", policy=POLICY)
        # Even a cold-start writer may not overwrite rejected corrupted state.
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_CORRUPT"):
            save_defense_checkpoint(
                db,
                memory=memory,
                defense=state,
                policy=POLICY,
                revision=1,
                previous=None,
            )

    # Fresh database: expected revision detects reset; no expectation is cold start.
    fresh = tmp_path / "fresh.db"
    with _db(fresh) as db, db:
        with pytest.raises(ValueError, match="ACS_STALE_CHECKPOINT"):
            load_defense_checkpoint(
                db, account=ACCOUNT, currency="USD", policy=POLICY, expected_revision=1
            )
        assert (
            load_defense_checkpoint(db, account=ACCOUNT, currency="USD", policy=POLICY)
            is None
        )
        save_defense_checkpoint(
            db, memory=memory, defense=state, policy=POLICY, revision=1, previous=None
        )
        # Cold duplicate/reset is never idempotent at the paired CAS layer.
        with pytest.raises(ValueError, match="ACS_STALE_CHECKPOINT"):
            save_defense_checkpoint(
                db,
                memory=memory,
                defense=state,
                policy=POLICY,
                revision=1,
                previous=None,
            )


def test_scope_mismatch_and_non_append_only_pair_are_rejected(tmp_path):
    path = tmp_path / "acs.db"
    mem_a = _mem()
    state_a = _report(mem_a, DefenseState(), event_id="cold-1").defense
    cp_a = DefenseCheckpoint(mem_a, state_a, POLICY, 1)
    other = _mem("acct-other")
    state_other = _report(other, DefenseState(), event_id="cold-1").defense
    with _db(path) as db, db:
        save_defense_checkpoint(
            db, memory=mem_a, defense=state_a, policy=POLICY, revision=1, previous=None
        )
        # A memory-only reset (fresh start without extends) is not append-only.
        later = BASE + timedelta(minutes=2)
        reset_mem = CapitalMemory.start(
            account=ACCOUNT, currency="USD", equity=D(2000), at=later
        )
        next_defense = state_a.advance(
            drawdown=D(0),
            defense_at=D("0.20"),
            recover_below=D("0.08"),
            confirmations=0,
            evidence_ok=True,
            event_id="later-tick",
            at=later,
        )
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_NOT_APPEND_ONLY"):
            save_defense_checkpoint(
                db,
                memory=reset_mem,
                defense=next_defense,
                policy=POLICY,
                revision=2,
                previous=cp_a,
            )
        # Another account's valid payload swapped into this key is scope mismatch.
        payload_other = json.dumps(
            {
                "schema_version": 1,
                "revision": 1,
                "policy": POLICY,
                "memory": other.serialize(),
                "defense": state_other.serialize(
                    account="acct-other",
                    currency="USD",
                    revision=1,
                    policy=POLICY,
                    at=BASE,
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        db.execute(
            "UPDATE acs_pair_v1 SET payload=?,digest=? WHERE account=? AND currency=?",
            (payload_other, sha256(payload_other.encode()).hexdigest(), ACCOUNT, "USD"),
        )
    with _db(path) as db, pytest.raises(ValueError, match="ACS_CHECKPOINT_SCOPE"):
        load_defense_checkpoint(db, account=ACCOUNT, currency="USD", policy=POLICY)


def test_same_timestamp_different_drawdown_fails_closed_on_save_and_load(tmp_path):
    path = tmp_path / "drawdown.db"
    memory = _mem()
    assert memory.drawdown == D(0)
    state = DefenseState().advance(
        drawdown=D("0.01"),
        defense_at=D("0.20"),
        recover_below=D("0.08"),
        confirmations=0,
        evidence_ok=True,
        event_id="same-time-other-dd",
        at=BASE,
    )
    assert (
        state.serialize(
            account=ACCOUNT, currency="USD", revision=1, policy=POLICY, at=BASE
        )["last_at"]
        == BASE.isoformat()
    )
    with _db(path) as db, db:
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_DRAWDOWN"):
            save_defense_checkpoint(
                db,
                memory=memory,
                defense=state,
                policy=POLICY,
                revision=1,
                previous=None,
            )
        assert (
            load_defense_checkpoint(db, account=ACCOUNT, currency="USD", policy=POLICY)
            is None
        )

    valid = _report(memory, DefenseState(), event_id="cold-1").defense
    with _db(path) as db, db:
        save_defense_checkpoint(
            db, memory=memory, defense=valid, policy=POLICY, revision=1, previous=None
        )
        data = json.loads(
            db.execute(
                "SELECT payload FROM acs_pair_v1 WHERE account=? AND currency=?",
                (ACCOUNT, "USD"),
            ).fetchone()[0]
        )
        data["defense"]["last_signature"][0] = "0.01"
        tampered = json.dumps(data, sort_keys=True, separators=(",", ":"))
        db.execute(
            "UPDATE acs_pair_v1 SET payload=?,digest=? WHERE account=? AND currency=?",
            (tampered, sha256(tampered.encode()).hexdigest(), ACCOUNT, "USD"),
        )
    with _db(path) as db:
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_DRAWDOWN"):
            load_defense_checkpoint(db, account=ACCOUNT, currency="USD", policy=POLICY)
        with pytest.raises(ValueError, match="ACS_CHECKPOINT_DRAWDOWN"):
            save_defense_checkpoint(
                db,
                memory=memory,
                defense=valid,
                policy=POLICY,
                revision=1,
                previous=None,
            )
