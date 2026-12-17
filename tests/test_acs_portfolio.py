from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from forex_ai.risk.acs_competence import NetObservation

from forex_ai.risk.acs_defense import DefenseState
from forex_ai.risk.acs_maturity import MaturityObservation
from forex_ai.risk.acs_memory import CapitalMemory
from forex_ai.risk.acs_portfolio import CapitalRules, Opportunity, propose_portfolio


def test_equal_experience_is_not_equal_competence_and_cannot_raise_authority():
    now = datetime(2026, 1, 15, tzinfo=UTC)
    rules = CapitalRules(
        small_limit=D(1000),
        growth_fraction=D("0.02"),
        survival_fraction=D("0.01"),
        defense_at=D("0.2"),
        recover_below=D("0.1"),
        curve="power",
        min_cycles=2,
        min_clusters=4,
        expiry=timedelta(days=30),
    )
    memory = CapitalMemory.start(account="a", currency="USD", equity=D(10000), at=now)

    def proposal(sign):
        items = []
        for strategy in ("positive", "negative"):
            observations = tuple(
                NetObservation(
                    "a:" + strategy,
                    str(i),
                    now - timedelta(days=9 - i),
                    D(sign if strategy == "positive" else -sign),
                )
                for i in range(8)
            )
            items.append(
                Opportunity(
                    strategy,
                    "a:" + strategy,
                    "gold",
                    D(1),
                    D(50),
                    D(30),
                    D("0.01"),
                    observations,
                )
            )
        history = tuple(
            MaturityObservation(
                "a", now - timedelta(days=9 - i), str(i // 2), str(i), "win"
            )
            for i in range(8)
        )
        return propose_portfolio(
            memory=memory,
            history=history,
            opportunities=items,
            rules=rules,
            defense=DefenseState(),
            inception_at=now - timedelta(days=10),
            event_id="tick",
            available=D(20),
            slots=2,
            group_caps={"gold": D(10)},
            recovery_confirmations=0,
        )

    for sign, winner, loser in (
        (1, "positive", "negative"),
        (-1, "negative", "positive"),
    ):
        report = proposal(sign)
        assert report.activation_allowed is False
        assert 0 < report.budgets[winner] <= D(10)
        assert report.budgets[loser] == 0
