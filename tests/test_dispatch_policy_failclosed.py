"""Exercise main's real fresh-dispatch policy, with isolated broker/service boundaries.

Harness follows test_execute_pending_strategy_ids; no journal, network or MT5 IO.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

import scripts.execute_pending as worker
from forex_ai.risk.capital_profile import resolve_instance_capital_policy, risk_decision_fingerprint
from forex_ai.risk.profile import RiskProfile


@dataclass(frozen=True)
class Context:
    tick_age_seconds: Decimal = Decimal(0)
    active_intent_ids: tuple = ()
    existing_positions: tuple = ()
    pending_exposures: tuple = ()


@dataclass(frozen=True)
class Risk:
    candidate_id: str = "candidate"
    normalized_symbol: str = "XAUUSDm"
    approved: bool = True
    sizing_multiplier: Decimal = Decimal(1)
    executable_entry: Decimal = Decimal("2000.10")
    risk_profile_fingerprint: str = "risk-fp"
    reason_codes: tuple = ()
    applied_config_fingerprint: str | None = None
    capital_policy_fingerprint: str | None = None
    risk_decision_fingerprint: str | None = None


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    """Only bypass serial lock; execute real main and its fresh_revalidate closure."""
    now = datetime.now(timezone.utc)
    monkeypatch.setattr("forex_ai.macro.calendar_snapshot.entry_guard", lambda *_: (None, None))
    config = NS(fingerprint="fp", symbols=("XAUUSD",),
                parameters={"fixed_lot": "0.02", "decision_timeframe":"M15"},
                version=NS(strategy_id="smc_pro_fvg"), resolved_instance_id="smc-primary",
                package_fingerprint=None, preset_fingerprint=None)
    candidate = NS(strategy_id="smc_pro_fvg", instance_id="smc-primary",
                   strategy_config_fingerprint="fp", proposed_volume=Decimal("0.03"),
                   symbol="XAUUSDm", canonical_symbol="XAUUSD", decision_timeframe="M15")
    state = NS(config=config, candidate=candidate, fresh_error=None, lookups=[],
                loads=0, result=None, sends=0, risk_calls=0, fixed_volume=None, action=1,
                 profile={"fixed_volume": "0.04"}, revision="a"*64, legacy_approval=False, strategies={})
    account = {"trade_allowed": True, "trade_expert": True}
    contract = NS(symbol="XAUUSDm", point=0.01)
    tick = NS(symbol="XAUUSDm", time_msc=int(now.timestamp() * 1000), ask=2000.2, bid=2000)
    broker = NS(contracts=(contract,), ticks=(tick,), account=NS(identity_fingerprint="acct", captured_at_utc=now,
                    equity=10000,margin_free=10000,currency="USD"),
                recent_orders=(), recent_deals=(), positions=(), pending_orders=(), reconciled_at_utc=now)
    synced = NS(ready=True, broker_state=broker, safety=object(), raw_account=account,
                reason="", symbol_mapping={"XAUUSD": "XAUUSDm"})
    profile = RiskProfile(max_risk_per_trade_pct=Decimal("10"),
        max_total_open_risk_pct=Decimal("20"), daily_loss_limit_pct=Decimal("20"),
        weekly_loss_limit_pct=Decimal("30"), max_active_orders=5)
    approved_policy = resolve_instance_capital_policy(config, dict(state.profile),
        account_fingerprint="acct", risk_profile=profile)
    risk = Risk(risk_profile_fingerprint=profile.fingerprint,applied_config_fingerprint=state.revision,
        capital_policy_fingerprint=approved_policy.fingerprint,
        risk_decision_fingerprint=risk_decision_fingerprint(approved_policy,
            candidate_id="candidate", config_revision=state.revision))

    def lookup(key):
        state.lookups.append(key)
        if isinstance(state.config, Exception):
            raise state.config
        return state.config

    snapshot = NS(config_for=lookup, source_path=tmp_path / "strategy.yaml", strategies=state.strategies,
                  fingerprint=state.revision, operating_profile_for=lambda key: state.profile)

    def load_snapshot(**kw):
        assert kw == {"allow_last_good": False}
        state.loads += 1
        if state.loads > 1 and state.fresh_error:
            raise state.fresh_error
        return replace_snapshot()

    def replace_snapshot():
        return NS(**{**vars(snapshot), "fingerprint": state.revision})

    class Client:
        def __init__(self, _): pass
        def account_info(self): return account
        def terminal_info(self): return {"connected": True, "trade_allowed": True, "tradeapi_disabled": False}
        def execution_constants(self): return {"ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1, "TRADE_ACTION_DEAL": 1}
        def order_calc_profit(self, *a): return -1
        def order_calc_margin(self, *a): return 1
        def order_check(self, _): return {"retcode": 0}
        def order_send(self, _): state.sends += 1

    class Coordinator:
        def __init__(self, **kw): pass
        def sync_once(self, **kw): return synced
        def close(self): pass

    def intent():
        # The real OrderIntent has all protection geometry; the fixture must
        # expose it so retrospective telemetry capture can stay non-authoritative.
        return NS(
            intent_id="intent", candidate_id="candidate", symbol="XAUUSDm",
            side="BUY", volume=Decimal("0.03"),
            entry=Decimal("2000.10"), stop_loss=Decimal("1995.10"),
            take_profit=Decimal("2010.10"), created_at_utc=now,
            state=NS(value="PREFLIGHT_PASSED"), last_reason="",
        )

    class Service:
        def __init__(self, **kw): pass
        def create_intent(self, *a, **kw): return intent()
        def send_once(self, _, **kw):
            state.result = kw["fresh_revalidate"](intent())
            if state.result.approved:
                evidence=kw["fresh_capacity"]()
                assert evidence is not None and evidence.profile_fingerprint==state.result.risk_profile_fingerprint
                kw["send"](kw["request"])
            return intent()
        def reconcile(self, *a, **kw): return NS(intent=intent())

    class Engine:
        def __init__(self, _): pass
        def evaluate(self, *a, **kw):
            state.risk_calls += 1
            policy = a[0].effective_capital_policy
            state.fixed_volume = policy.fixed_volume
            state.approved_volume = kw["approved_volume"]
            state.approved_limit_entry = kw["approved_limit_entry"]
            return replace(risk, applied_config_fingerprint=a[0].config_revision,
                capital_policy_fingerprint=policy.fingerprint,
                risk_decision_fingerprint=risk_decision_fingerprint(policy,
                    candidate_id="candidate", config_revision=a[0].config_revision))

    patches = dict(
        load_runtime_config=lambda: NS(db_path=tmp_path / "never-written.db", symbols=("XAUUSD",)),
        initialize=lambda *a: None, record_strategy_applied=lambda *a, **kw: None,
        record_financial_policy_applied=lambda *a, **kw: None,
        record_terminal_readiness=lambda *a, **kw: None, log_audit_event=lambda *a, **kw: None,
        load_execution_enabled=lambda: True, load_strategy_snapshot=load_snapshot,
        required_raw_bars=lambda *a, **kw: 80, compute_history_requirements=lambda *a: {},
        MT5Client=Client, MT5ResyncCoordinator=Coordinator, execution_blockers=lambda *a, **kw: (),
        account_matches=lambda *a: True, assert_account_matches=lambda *a, **kw: None,
        latest_approved_risk_result=lambda *a, **kw: Risk() if state.legacy_approval else risk, load_candidate=lambda *a: candidate,
        GuardedExecutionService=Service, build_smart_trade_request=lambda *a, **kw: {"action": state.action},
        # No journal writes in this dispatch-policy fixture: async telemetry
        # never determines whether deterministic fresh-risk is approved.
        ExecutionSafetyAdvisoryQueue=lambda *_a: NS(enqueue=lambda *_a, **_kw: True),
        MT5RetcodeClassifier=lambda *a: NS(classify=lambda _: None),
        build_risk_context=lambda *a, **kw: Context(),
        load_risk_profile=lambda **kw: profile,
        effective_risk_profile=lambda p, _: p, BrokerAwareRiskEngine=Engine,
        candidate_input=lambda *a, **kw: NS(**kw),
        new_entries_allowed=lambda *a: True,
    )
    for name, value in patches.items():
        monkeypatch.setattr(worker, name, value)
    monkeypatch.setenv("FOREX_AI_FIXED_LOT", "0.07")

    def run():
        assert __import__("inspect").unwrap(worker.main)() == 0
        assert state.result is not None
        return state

    state.run = run
    return state


@pytest.mark.parametrize("config", [None, NS(fingerprint="fp", parameters=None)])
def test_missing_current_config_blocks(dispatch, config):
    dispatch.config = config
    state = dispatch.run()
    assert not state.result.approved
    assert "STRATEGY_CONFIG_UNAVAILABLE" in state.result.reason_codes
    assert state.sends == 0


def test_fresh_loader_rejection_does_not_reuse_startup_snapshot(dispatch):
    dispatch.fresh_error = ValueError("current file invalid")
    state = dispatch.run()
    assert state.loads == 2
    assert not state.result.approved
    assert "STRATEGY_CONFIG_UNAVAILABLE" in state.result.reason_codes
    assert state.sends == 0


@pytest.mark.parametrize("strategy,proposed", [
    ("smc_pro_fvg", Decimal("0.03")),
    ("smc_pro_fvg", None),
    ("super_nova", Decimal("0.03")),
    ("super_nova", None),
])
def test_matching_native_config_uses_approved_operating_volume(dispatch, strategy, proposed):
    dispatch.candidate.strategy_id = strategy
    dispatch.candidate.proposed_volume = proposed
    state = dispatch.run()
    assert state.result.approved
    assert state.sends == 1
    assert state.loads == 2
    assert state.lookups == ["smc-primary"]
    assert state.fixed_volume == Decimal("0.04")
    assert state.approved_volume == Decimal("0.03")
    assert state.approved_limit_entry is None


@pytest.mark.parametrize("reason", ["MACRO_EVENT_BLACKOUT", "ECONOMIC_CALENDAR_MISSING", "ECONOMIC_CALENDAR_STALE"])
def test_fresh_dispatch_rejects_unsafe_calendar(dispatch, monkeypatch, reason):
    monkeypatch.setattr("forex_ai.macro.calendar_snapshot.entry_guard", lambda *_: (reason, None))
    state = dispatch.run()
    assert not state.result.approved
    assert reason in state.result.reason_codes
    assert state.sends == 0


def test_new_steward_demotion_stops_an_existing_approval_before_send(dispatch, monkeypatch):
    monkeypatch.setattr("forex_ai.strategy.certificates.certificate_candidate_filter", lambda *a, **kw: None)
    for name in ("smc-primary", "other-a", "other-b", "other-c"):
        config = NS(**{**vars(dispatch.config), "resolved_instance_id": name})
        dispatch.strategies[name] = NS(can_trade=True, config=config)
    monkeypatch.setattr(worker, "load_active_steward_advisory", lambda *_: {
        "effective_mode": "RANKING_ACTIVE",
        "recent_performance": [{"scope": ["XAUUSD", "acct", "smc-primary", "fp"],
                                "cold_since": "2026-12-10T00:00:00+00:00"}],
    })
    state = dispatch.run()
    assert not state.result.approved
    assert state.result.reason_codes == ("STEWARD_SHADOW_DEMOTION:COLD_STREAK",)
    assert state.sends == 0


def test_pending_dispatch_prices_frozen_limit_entry(dispatch):
    dispatch.action = 5
    state = dispatch.run()
    assert state.approved_volume == Decimal("0.03")
    assert state.approved_limit_entry == Decimal("2000.10")


@pytest.mark.parametrize("strategy", ["smc_pro_fvg_v2", "super_nova_v1"])
def test_historical_alias_still_requires_current_matching_policy(dispatch, strategy):
    dispatch.candidate.strategy_id = strategy
    del dispatch.candidate.instance_id
    dispatch.config = KeyError("no current policy")
    state = dispatch.run()
    assert not state.result.approved
    assert "STRATEGY_CONFIG_UNAVAILABLE" in state.result.reason_codes
    assert state.sends == 0


@pytest.mark.parametrize("strategy", ["smc_pro_fvg", "smc_pro_fvg_v2"])
def test_v3_bound_type_without_instance_id_never_uses_global_lot(dispatch, strategy):
    dispatch.candidate.strategy_id = strategy
    dispatch.candidate.proposed_volume = None
    del dispatch.candidate.instance_id
    state = dispatch.run()
    assert state.result.approved
    assert state.fixed_volume == Decimal("0.04")


@pytest.mark.parametrize("mode", ["closed", "error", "open"])
def test_current_session_policy_is_enforced_with_proposed_volume(dispatch, monkeypatch, mode):
    session = {"fixture": "fresh-session"}
    dispatch.config.parameters["session"] = session
    calls = []

    def session_check(now, spec, symbol):
        calls.append((spec, symbol))
        if mode == "error":
            raise ValueError("session invalid")
        return mode == "open", {"reason": "OUTSIDE_SESSION_WINDOW"}

    monkeypatch.setattr("forex_ai.strategy.v3.session.is_session_open", session_check)
    state = dispatch.run()
    assert calls == [(session, "XAUUSDm")]
    # SRC29-08 (2026-12-01): a session-check ERROR fails closed.
    assert state.result.approved is (mode == "open")
    assert state.sends == int(mode == "open")
    if mode == "closed":
        assert "OUTSIDE_SESSION_WINDOW" in state.result.reason_codes


def test_weekend_cutoff_remains_independent(dispatch, monkeypatch):
    monkeypatch.setattr(worker, "new_entries_allowed", lambda *a: False)
    state = dispatch.run()
    assert not state.result.approved
    assert "WEEKEND_ENTRY_CUTOFF" in state.result.reason_codes
    assert state.sends == 0


@pytest.mark.parametrize("failure", [KeyError("removed instance"), ValueError("invalid current config")])
def test_fresh_config_lookup_failure_blocks_dispatch(dispatch, failure):
    dispatch.config = failure
    state = dispatch.run()
    assert not state.result.approved
    assert "STRATEGY_CONFIG_UNAVAILABLE" in state.result.reason_codes
    assert state.sends == 0


@pytest.mark.parametrize("strategy,proposed", [
    ("smc_pro_fvg", Decimal("0.03")),
    ("smc_pro_fvg", None),
    ("super_nova", Decimal("0.03")),
    ("super_nova", None),
])
@pytest.mark.parametrize("fingerprint", ["stale", None, ""])
def test_all_native_sizing_branches_require_matching_config(dispatch, strategy, proposed, fingerprint):

    dispatch.candidate.strategy_id = strategy
    dispatch.candidate.proposed_volume = proposed
    dispatch.candidate.strategy_config_fingerprint = fingerprint
    state = dispatch.run()
    assert not state.result.approved
    reason = "STRATEGY_PARAMETERS_CHANGED"
    assert reason in state.result.reason_codes
    assert state.sends == 0


@pytest.mark.parametrize("field,value,reason", [
    ("symbol", "EURUSDm", "CANDIDATE_SYMBOL_MISMATCH"),
    ("decision_timeframe", "M5", "DECISION_TIMEFRAME_MISMATCH"),
    ("canonical_symbol", "BTCUSD", "SYMBOL_MAPPING_IDENTITY_MISMATCH"),
])
def test_wrong_candidate_scope_never_reaches_risk_or_send(dispatch, field, value, reason):
    setattr(dispatch.candidate, field, value)
    state = dispatch.run()
    assert not state.result.approved
    assert reason in state.result.reason_codes
    assert state.risk_calls == 0
    assert state.sends == 0


def test_unscoped_current_policy_never_reaches_risk_or_send(dispatch):
    dispatch.config.symbols = ()
    state = dispatch.run()
    assert not state.result.approved
    assert "SYMBOL_SCOPE_UNASSIGNED" in state.result.reason_codes
    assert state.risk_calls == 0
    assert state.sends == 0


def test_changed_applied_revision_blocks_before_send(dispatch):
    dispatch.revision = "b"*64
    state = dispatch.run()
    assert not state.result.approved
    assert "CAPITAL_POLICY_CHANGED" in state.result.reason_codes
    assert state.sends == state.risk_calls == 0


def test_changed_operating_profile_blocks_before_send(dispatch):
    dispatch.profile = {"fixed_volume": "0.05"}
    state = dispatch.run()
    assert not state.result.approved
    assert "CAPITAL_POLICY_CHANGED" in state.result.reason_codes
    assert state.sends == state.risk_calls == 0


def test_unbound_legacy_approval_requires_rescan(dispatch):
    dispatch.legacy_approval = True
    state = dispatch.run()
    assert not state.result.approved
    assert "CAPITAL_POLICY_CHANGED" in state.result.reason_codes
    assert state.sends == state.risk_calls == 0
