from decimal import Decimal
import json
import pytest
from forex_ai.risk.sizing_policy import load_sizing_policy, load_sizing_profile
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine

def test_default_baseline_has_no_additional_cap():
    p=load_sizing_policy()
    assert load_sizing_profile(p,"LEVEL_COMPOUND")[1].max_risk_per_trade_pct is None
    assert load_sizing_profile(p,"CAP_1PCT")[1].max_risk_per_trade_pct==1
    assert TieredCompoundRiskEngine(Decimal(1000),policy=p).evaluate_budget(Decimal(1000)).risk_budget==30

def test_config_changes_level_budget_and_fingerprint(tmp_path):
    p=load_sizing_policy();d=p.model_dump(mode="json")
    d["bands"][3]["risk_fraction"]="0.04"
    f=tmp_path/"policy.json";f.write_text(json.dumps(d))
    changed=load_sizing_policy(f)
    assert changed.fingerprint!=p.fingerprint
    assert TieredCompoundRiskEngine(Decimal(1000),policy=changed).evaluate_budget(Decimal(1000)).risk_budget==40

def test_invalid_schema_and_unknown_profile(tmp_path):
    p=load_sizing_policy();d=p.model_dump(mode="json");d["schema_version"]=2
    f=tmp_path/"policy.json";f.write_text(json.dumps(d))
    with pytest.raises(ValueError):load_sizing_policy(f)
    with pytest.raises(ValueError):load_sizing_profile(p,"typo")
