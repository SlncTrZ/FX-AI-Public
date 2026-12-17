"""First-run Owner Console contracts: no creds, CAS, account identity and V0."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from forex_ai.dashboard.setup_v2 import (
    SetupDenied, _telegram_status, apply_owner_settings, confirm_mt5_binding,
    preview_mt5_binding, read_owner_setup,
)
from forex_ai.journal.db import initialize
from forex_ai.risk.account_guard import load_bound_fingerprint
from forex_ai.runtime.level_reset import recorded_baseline


@pytest.fixture
def fixture_config(tmp_path):
    path = tmp_path / "config"
    path.mkdir()
    for name in ("risk.yaml", "llm.yaml", "app.yaml", "sizing-policy.json"):
        (path / name).write_bytes((Path("config") / name).read_bytes())
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    db = tmp_path / "journal.db"
    initialize(db)
    save_trading_control(db, TradingControlState(armed=False, kill_switch=True, reason="setup_fixture"))
    return path


def _rev(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _settings(section, rev, **changes):
    return {"section": section, "expected_revision": rev, "changes": changes}


def test_first_run_readiness_does_not_require_mt5_and_does_not_disclose_secrets(fixture_config, tmp_path):
    snapshot = read_owner_setup(config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert snapshot["readiness"]["core_config"] == "READY"
    assert snapshot["readiness"]["journal"] == "READY"
    assert read_owner_setup(config_dir=fixture_config, db_path=tmp_path/"missing.db")["readiness"]["journal"] == "SETUP_REQUIRED"
    assert snapshot["readiness"]["broker"] == "NOT_CHECKED"
    assert snapshot["readiness"]["trading"] == "DISARMED"
    assert snapshot["sections"]["risk"]["fields"]["max_active_orders"] == 1
    assert not any("password" in key or "api_hash" in key for sec in snapshot["sections"].values()
                   for key in sec.get("fields", {}))
    assert snapshot["secrets"]["api_hash_set"] is False


def test_risk_cas_validation_backup_and_preserves_authorization(fixture_config, tmp_path):
    risk = fixture_config/"risk.yaml"
    before = risk.read_bytes()
    result = apply_owner_settings(
        _settings("risk", _rev(risk), max_active_orders=12, min_margin_reserve_pct="25.5"),
        config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert result["status"] == "SAVED_RELOAD_REQUIRED"
    loaded = yaml.safe_load(risk.read_text())
    assert loaded["profile"]["max_active_orders"] == 12
    assert loaded["profile"]["min_margin_reserve_pct"] == "25.5"
    assert loaded["execution_enabled"] is False
    assert loaded["profile"]["kill_switch"] is False
    assert len(list(fixture_config.glob("risk.yaml.bak-*"))) == 1
    assert list(fixture_config.glob("risk.yaml.bak-*"))[0].read_bytes() == before
    if os.name != "nt":
        assert risk.stat().st_mode & 0o077 == 0
    with pytest.raises(SetupDenied, match="SETTINGS_REVISION_CONFLICT"):
        apply_owner_settings(
            _settings("risk", hashlib.sha256(before).hexdigest(), max_active_orders=9),
            config_dir=fixture_config, db_path=tmp_path/"journal.db")


def test_risk_cap_save_checks_symbol_override_before_writing(fixture_config, tmp_path):
    from decimal import Decimal

    from forex_ai.config import load_risk_profile

    risk = fixture_config / "risk.yaml"
    doc = yaml.safe_load(risk.read_bytes())
    doc["symbol_overrides"]["XAUUSD"]["max_risk_per_trade_pct"] = "0.8"
    risk.write_text(yaml.safe_dump(doc), encoding="utf-8")
    before = risk.read_bytes()

    with pytest.raises(SetupDenied, match="SETTINGS_SYMBOL_OVERRIDE_EXCEEDS_ACCOUNT_CAP"):
        apply_owner_settings(
            _settings("risk", _rev(risk), max_risk_per_trade_pct="0.5"),
            config_dir=fixture_config, db_path=tmp_path / "journal.db",
        )
    assert risk.read_bytes() == before
    assert not list(fixture_config.glob("risk.yaml.bak-*"))
    assert load_risk_profile(risk, symbol="XAUUSDm").max_risk_per_trade_pct == Decimal("0.8")

    doc["symbol_overrides"]["XAUUSD"]["max_risk_per_trade_pct"] = "0.4"
    risk.write_text(yaml.safe_dump(doc), encoding="utf-8")
    result = apply_owner_settings(
        _settings("risk", _rev(risk), max_risk_per_trade_pct="0.5"),
        config_dir=fixture_config, db_path=tmp_path / "journal.db",
    )
    assert result["status"] == "SAVED_RELOAD_REQUIRED"
    assert load_risk_profile(risk).max_risk_per_trade_pct == Decimal("0.5")
    assert load_risk_profile(risk, symbol="XAUUSDm").max_risk_per_trade_pct == Decimal("0.4")


@pytest.mark.parametrize("field", ("kill_switch", "initial_deposit_v0", "execution_enabled",
                                   "password", "api_key"))
def test_settings_cannot_change_authorization_baseline_or_credentials(fixture_config, tmp_path, field):
    risk = fixture_config/"risk.yaml"
    before = risk.read_bytes()
    with pytest.raises(SetupDenied, match="SETTINGS_FIELD_NOT_ALLOWED"):
        apply_owner_settings(
            _settings("risk", _rev(risk), **{field: False}),
            config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert risk.read_bytes() == before


def test_decision_model_settings_cas_and_invariants(fixture_config, tmp_path):
    path=fixture_config/"llm.yaml"
    result=apply_owner_settings(
        _settings("decision", _rev(path), model="deepseek-v4-pro",
                  **{"invocation.max_calls_per_day": 60,
                     "invocation.max_cost_usd_per_day": "1.25"}),
        config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert result["section"] == "decision"
    doc=yaml.safe_load(path.read_text())
    assert doc["model"] == "deepseek-v4-pro"
    assert doc["invocation"]["max_calls_per_day"] == 60
    assert doc["invocation"]["max_cost_usd_per_day"] == "1.25"
    with pytest.raises(SetupDenied, match="SETTINGS_MODEL_INVALID"):
        apply_owner_settings(_settings("decision", _rev(path), model="bad model\\nsecret"),
                             config_dir=fixture_config, db_path=tmp_path/"journal.db")




def test_decision_unlimited_defaults_and_cas_null_semantics(fixture_config, tmp_path):
    path = fixture_config / "llm.yaml"
    fields = read_owner_setup(
        config_dir=fixture_config, db_path=tmp_path/"journal.db"
    )["sections"]["decision"]["fields"]
    assert fields["invocation.max_calls_per_day"] is None
    assert fields["invocation.max_cost_usd_per_day"] is None
    before = yaml.safe_load(path.read_text())
    assert before["enabled"] is False
    assert before["thinking"]["enabled"] is False

    # Unlimited remains valid for a revision-guarded write, without toggling AI.
    result = apply_owner_settings(_settings(
        "decision", _rev(path), **{
            "invocation.max_calls_per_day": None,
            "invocation.max_cost_usd_per_day": None,
        },
    ), config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert result["status"] in ("UNCHANGED", "SAVED_RELOAD_REQUIRED")
    after = yaml.safe_load(path.read_text())
    assert after["invocation"]["max_calls_per_day"] is None
    assert after["invocation"]["max_cost_usd_per_day"] is None
    assert after["enabled"] is False
    assert after["thinking"]["enabled"] is False

    with pytest.raises(SetupDenied, match="SETTINGS_DECISION_BUDGET_INVALID"):
        apply_owner_settings(_settings(
            "decision", _rev(path), **{"invocation.max_calls_per_day": 0}
        ), config_dir=fixture_config, db_path=tmp_path/"journal.db")
    with pytest.raises(SetupDenied, match="SETTINGS_DECISION_BUDGET_INVALID"):
        apply_owner_settings(_settings(
            "decision", _rev(path), **{"invocation.max_cost_usd_per_day": "0"}
        ), config_dir=fixture_config, db_path=tmp_path/"journal.db")

def test_notification_recipient_settings_do_not_touch_telethon_secrets(fixture_config, tmp_path):
    env = fixture_config/"telegram.env"
    env.write_text("TELEGRAM_API_ID=\nTELEGRAM_API_HASH=\n")
    before=env.read_bytes()
    app=fixture_config/"app.yaml"
    result=apply_owner_settings(
        _settings("notifications", _rev(app), notify_user_id="123456789",
                  notify_channel_id="-1001234567890"),
        config_dir=fixture_config,db_path=tmp_path/"journal.db")
    assert result["section"] == "notifications"
    doc=yaml.safe_load(app.read_text())
    assert doc["notifications"]["notify_user_id"] == "123456789"
    assert doc["notifications"]["notify_channel_id"] == "-1001234567890"
    assert env.read_bytes() == before


def test_armed_state_refuses_file_change(fixture_config, tmp_path, monkeypatch):
    from forex_ai.journal import integration_repository
    path=fixture_config/"risk.yaml"
    db=tmp_path/"trading.db"
    initialize(db)
    monkeypatch.setattr(integration_repository, "load_trading_control",
                        lambda _: SimpleNamespace(armed=True))
    before=path.read_bytes()
    assert read_owner_setup(config_dir=fixture_config, db_path=db)["readiness"]["trading"] == "CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED"
    with pytest.raises(SetupDenied, match="SETTINGS_DISARM_REQUIRED"):
        apply_owner_settings(_settings("risk", _rev(path), max_active_orders=3),
                             config_dir=fixture_config, db_path=db)
    assert path.read_bytes()==before


def test_config_with_sensitive_key_refuses_any_rewrite(fixture_config, tmp_path):
    path=fixture_config/"app.yaml"
    with path.open("a") as fh:
        fh.write("\nsecurity:\n  password: null\n")
    before=path.read_bytes()
    with pytest.raises(SetupDenied, match="SETTINGS_CREDENTIAL_KEY_PRESENT"):
        apply_owner_settings(_settings("notifications", _rev(path), notify_user_id="123"),
                             config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert path.read_bytes()==before


class FakeMT5:
    def __init__(self, account): self.account=account
    def account_info(self): return dict(self.account)


def _fake_account(*, equity="10000", login=1100):
    return {"login": login, "server": "Demo-Server", "currency": "USD",
            "equity": float(equity), "balance": float(equity),
            "margin": 0.0, "margin_free": float(equity)}


def test_mt5_preview_bind_idempotent_baseline_and_no_secret_output(tmp_path):
    db=tmp_path/"journal.db"
    initialize(db)
    binding=tmp_path/"account_fingerprint"
    broker=FakeMT5(_fake_account())
    preview=preview_mt5_binding(client=broker)
    assert preview["status"] == "PREVIEW_ONLY"
    assert "password" not in json.dumps(preview).lower()
    assert not binding.exists()
    req={"expected_fingerprint":preview["fingerprint"],"confirmation":"BIND ACCOUNT"}
    bound=confirm_mt5_binding(req,client=broker,db_path=db,binding_path=binding)
    assert bound["status"] == "BOUND_LEVEL0_ANCHORED"
    assert bound["v0"] == "10000.0"
    assert bound["trading_authorized"] is False
    assert load_bound_fingerprint(binding) == preview["fingerprint"]
    broker.account["equity"]=13000.0
    broker.account["balance"]=13000.0
    again=confirm_mt5_binding(req,client=broker,db_path=db,binding_path=binding)
    assert again["v0"] == "10000.0", "Re-login must not reset V0"
    assert "password" not in json.dumps(bound).lower()


def test_mt5_binding_fails_closed_on_account_swap_and_arm(tmp_path,monkeypatch):
    from forex_ai.journal import integration_repository
    db=tmp_path/"journal.db"
    initialize(db)
    bind=tmp_path/"account_fingerprint"
    broker=FakeMT5(_fake_account())
    good=preview_mt5_binding(client=broker)["fingerprint"]
    broker.account["login"]=2200
    with pytest.raises(SetupDenied, match="MT5_ACCOUNT_CHANGED"):
        confirm_mt5_binding({"expected_fingerprint":good,"confirmation":"BIND ACCOUNT"},
                            client=broker,db_path=db,binding_path=bind)
    assert not bind.exists()
    current=preview_mt5_binding(client=broker)["fingerprint"]
    monkeypatch.setattr(integration_repository,"load_trading_control",
                        lambda _: SimpleNamespace(armed=True))
    with pytest.raises(SetupDenied,match="MT5_BIND_DISARM_REQUIRED"):
        confirm_mt5_binding({"expected_fingerprint":current,"confirmation":"BIND ACCOUNT"},
                            client=broker,db_path=db,binding_path=bind)
    assert not bind.exists()


def test_migration_preflight_is_read_only_and_core_install_refuses_live_tree(tmp_path):
    from scripts.first_run import migration_preflight, core_first_install
    home=tmp_path/"home"
    app=home/"apps/forex-ai"
    app.mkdir(parents=True)
    (app/"release_bundle.json").write_text(json.dumps({"release_tag":"v0.2.1","git_sha":"c"*40}))
    config=home/".config/forex-ai"
    config.mkdir(parents=True)
    (config/"account_fingerprint").write_text("a"*64)
    data=home/".local/share/forex-ai"
    data.mkdir(parents=True)
    (data/"forex.db").write_bytes(b"test database marker")
    before=sorted(str(p.relative_to(home)) for p in home.rglob("*"))
    result=migration_preflight(home=home)
    assert result["status"]=="LEGACY_LAYOUT_MIGRATION_REQUIRED"
    assert result["read_only"] is True
    assert result["database"]["external_present"]
    assert result["account_binding_present"]
    assert result["installed_release"]["release_tag"]=="v0.2.1"
    with pytest.raises(ValueError,match="CORE_INSTALL_EXISTING_STATE_USE_MIGRATION"):
        core_first_install(source_root=Path.cwd(),app_root=app,runtime_venv=tmp_path/"venv")
    after=sorted(str(p.relative_to(home)) for p in home.rglob("*"))
    assert before==after


def test_settings_require_auditable_journal(fixture_config, tmp_path):
    risk = fixture_config/"risk.yaml"
    before = risk.read_bytes()
    with pytest.raises(SetupDenied, match="SETTINGS_AUDIT_DB_REQUIRED"):
        apply_owner_settings(_settings("risk", _rev(risk), max_active_orders=5),
                             config_dir=fixture_config, db_path=tmp_path/"missing.db")
    assert risk.read_bytes() == before



def _future_level_bands(doc):
    return [
        *doc["bands"][:-1],
        {"max_level": 99, "risk_fraction": "0.002"},
        {"max_level": 119, "risk_fraction": "0.001"},
        {"max_level": None, "risk_fraction": "0.0005"},
    ]


def test_owner_level_bands_100_120_exact_decimal_cas_and_owner_only(fixture_config, tmp_path):
    from decimal import Decimal as D
    from forex_ai.risk.sizing_policy import load_sizing_policy
    from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
    policy_file = fixture_config / "sizing-policy.json"
    original = policy_file.read_bytes()
    data = json.loads(original)
    bands = _future_level_bands(data)
    status = read_owner_setup(config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert status["sections"]["level"]["status"] == "AVAILABLE"
    assert status["sections"]["level"]["fields"]["bands"][-1]["risk_fraction"] == "0.002"
    output = apply_owner_settings(_settings("level", _rev(policy_file), bands=bands),
                                  config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert output["status"] == "SAVED_RELOAD_REQUIRED"
    assert "candidate-scan" in output["requires_restart"]
    policy = load_sizing_policy(policy_file)
    engine = TieredCompoundRiskEngine(D("10000"), policy=policy)
    assert engine.get_risk_pct(99) == D("0.002")
    assert engine.get_risk_pct(100) == D("0.001")
    assert engine.get_risk_pct(119) == D("0.001")
    assert engine.get_risk_pct(120) == D("0.0005")
    assert engine.get_risk_pct(200) == D("0.0005")
    assert policy_file.read_bytes() != original
    assert list(fixture_config.glob("sizing-policy.json.bak-*"))[0].read_bytes() == original
    with pytest.raises(SetupDenied, match="SETTINGS_REVISION_CONFLICT"):
        apply_owner_settings(_settings("level", hashlib.sha256(original).hexdigest(), bands=bands),
                             config_dir=fixture_config, db_path=tmp_path/"journal.db")


@pytest.mark.parametrize("fault", [
    "not_last_unbounded", "unsorted_boundaries", "negative_risk", "oversized_risk",
    "boolean_level", "wrong_fields", "numeric_risk",
])
def test_level_bands_fail_closed_and_do_not_write(fixture_config, tmp_path, fault):
    policy_file = fixture_config / "sizing-policy.json"
    before = policy_file.read_bytes()
    bands = _future_level_bands(json.loads(before))
    if fault == "not_last_unbounded": bands[-1]["max_level"] = 120
    if fault == "unsorted_boundaries": bands[-2]["max_level"] = 85
    if fault == "negative_risk": bands[-1]["risk_fraction"] = "-0.0005"
    if fault == "oversized_risk": bands[-1]["risk_fraction"] = "1.1"
    if fault == "boolean_level": bands[-2]["max_level"] = True
    if fault == "wrong_fields": bands[-1]["secret"] = "not accepted"
    if fault == "numeric_risk": bands[-1]["risk_fraction"] = 0.0005
    with pytest.raises(SetupDenied):
        apply_owner_settings(_settings("level", _rev(policy_file), bands=bands),
                             config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert policy_file.read_bytes() == before


def test_level_does_not_change_when_armed(fixture_config, tmp_path, monkeypatch):
    from forex_ai.journal import integration_repository
    monkeypatch.setattr(integration_repository, "load_trading_control",
                        lambda _: SimpleNamespace(armed=True))
    file = fixture_config/"sizing-policy.json"
    before = file.read_bytes()
    with pytest.raises(SetupDenied, match="SETTINGS_DISARM_REQUIRED"):
        apply_owner_settings(_settings("level", _rev(file),
                                      bands=_future_level_bands(json.loads(before))),
                             config_dir=fixture_config, db_path=tmp_path/"journal.db")
    assert file.read_bytes() == before



def test_core_first_install_is_core_only_and_fails_before_writing_to_existing_state(tmp_path, monkeypatch):
    from scripts import first_run
    release = tmp_path/"trusted-release"
    release.mkdir()
    ui = release/"dashboard/ui/dist"
    ui.mkdir(parents=True)
    (ui/"index.html").write_text("synthetic-ui")
    home = tmp_path/"operator"
    app = home/"apps/forex-ai"
    env = home/".venvs/forex-ai-core"
    config = home/".config/forex-ai"
    data = home/".local/share/forex-ai"
    calls = []
    def fake_bootstrap(**kw):
        calls.append(kw)
        return {
            "install":{"status":"INSTALLED"},
            "status":"INSTALLED",
            "component_states":{"mt5":"skipped","telethon":"skipped","systemd":"skipped"},
        }
    monkeypatch.setattr(first_run.first_install, "bootstrap", fake_bootstrap)
    result=first_run.core_first_install(
        source_root=release, app_root=app, runtime_venv=env,
        config_dir=config, data_dir=data, prebuilt_ui_dir=ui, services=False,
    )
    assert result["status"]=="CORE_PROVISIONED"
    assert calls[0]["with_mt5"] is False
    assert calls[0]["with_telethon"] is False
    assert calls[0]["with_systemd"] is False
    assert calls[0]["runtime_venv"] == env
    assert calls[0]["config_dir"] == config
    assert calls[0]["data_dir"] == data
    assert not app.exists()

    config.mkdir(parents=True)
    (config/"account_fingerprint").write_text("a"*64)
    with pytest.raises(ValueError,match="CORE_INSTALL_EXISTING_OPERATOR_STATE_USE_MIGRATION"):
        first_run.core_first_install(source_root=release,app_root=app,runtime_venv=env,
                                    config_dir=config,data_dir=data,prebuilt_ui_dir=ui)
    assert len(calls)==1
    (config/"account_fingerprint").unlink()
    data.mkdir(parents=True)
    (data/"forex.db").write_bytes(b"synthetic-database")
    with pytest.raises(ValueError,match="CORE_INSTALL_EXISTING_OPERATOR_STATE_USE_MIGRATION"):
        first_run.core_first_install(source_root=release,app_root=app,runtime_venv=env,
                                    config_dir=config,data_dir=data,prebuilt_ui_dir=ui)
    assert len(calls)==1
    (data/"forex.db").unlink()
    app.mkdir(parents=True)
    with pytest.raises(ValueError,match="CORE_INSTALL_PATH_OVERLAP"):
        first_run.core_first_install(source_root=release,app_root=app,
                                    runtime_venv=app/"venv",config_dir=config,
                                    data_dir=data,prebuilt_ui_dir=ui)
    assert len(calls)==1


def test_live_armed_migration_inventory_is_read_only_and_never_disarms(tmp_path):
    from scripts.first_run import migration_preflight
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    base=tmp_path/"home"
    root=base/"apps/forex-ai"
    root.mkdir(parents=True)
    journal=base/".local/share/forex-ai/forex.db"
    journal.parent.mkdir(parents=True)
    initialize(journal)
    save_trading_control(journal, TradingControlState(armed=True,kill_switch=False,reason="live-fixture"))
    before=_rev(journal)
    result=migration_preflight(home=base)
    assert result["database"]["journal"]["armed"] is True
    assert result["next_gate"] == "LIVE_RUNTIME_PRESERVED_CUTOVER_DEFERRED"
    assert result["read_only"] is True
    assert _rev(journal)==before


def test_set_mt5_algo_trading_from_owner():
    from types import SimpleNamespace
    from forex_ai.dashboard.setup_v2 import SetupDenied, set_mt5_algo_trading_from_owner

    class FakeClient:
        def __init__(self, initial):
            self.allowed = initial

        def terminal_info(self):
            return None if self.allowed is None else SimpleNamespace(
                trade_allowed=self.allowed, tradeapi_disabled=False, connected=True,
            )

        def close(self):
            pass

    with pytest.raises(SetupDenied, match="ALGO_TRADING_TARGET_REQUIRED"):
        set_mt5_algo_trading_from_owner({}, client=FakeClient(False))

    with pytest.raises(SetupDenied, match="MT5_TERMINAL_INFO_UNAVAILABLE"):
        set_mt5_algo_trading_from_owner({"enabled": True}, client=FakeClient(None))

    c_on = FakeClient(True)
    called = []
    assert set_mt5_algo_trading_from_owner({"enabled": True}, client=c_on, toggle_fn=lambda: called.append(1)) == {
        "algo_trading": True, "changed": False,
    }
    assert called == []

    c_off = FakeClient(False)
    res_on = set_mt5_algo_trading_from_owner(
        {"enabled": True}, client=c_off, toggle_fn=lambda: setattr(c_off, "allowed", True),
    )
    assert res_on == {"algo_trading": True, "changed": True}

    res_off = set_mt5_algo_trading_from_owner(
        {"enabled": False}, client=c_off, toggle_fn=lambda: setattr(c_off, "allowed", False),
    )
    assert res_off == {"algo_trading": False, "changed": True}

    c_stuck = FakeClient(False)
    with pytest.raises(SetupDenied, match="MT5_ALGO_TRADING_TOGGLE_FAILED"):
        set_mt5_algo_trading_from_owner({"enabled": True}, client=c_stuck, toggle_fn=lambda: None)
