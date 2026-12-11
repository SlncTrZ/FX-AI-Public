"""Retired certificate issuance CLI returns explicit retirement notice."""
from __future__ import annotations


def test_issue_strategy_certificate_cli_is_retired(capsys):
    from scripts.issue_strategy_certificate import main

    rc = main([])
    assert rc == 2
    err = capsys.readouterr().err
    assert "CERTIFICATES_RETIRED" in err
