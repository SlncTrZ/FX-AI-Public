import pytest

from forex_ai.release_preflight import assess_release_account


@pytest.mark.parametrize("mode", ["DEMO", "REAL", "CONTEST", "UNKNOWN"])
def test_release_uses_broker_binding_for_every_account(mode):
    verified = assess_release_account(mode=mode, bound=True)
    assert verified.permitted and verified.reason_code == "RELEASE_BROKER_VERIFIED"
    denied = assess_release_account(mode=mode, bound=False)
    assert not denied.permitted and denied.reason_code == "RELEASE_ACCOUNT_UNBOUND"
