"""Read-only broker binding gate for release activation."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReleaseAccountDecision:
    permitted: bool
    reason_code: str
    mode: str


def assess_release_account(*, mode: str, bound: bool) -> ReleaseAccountDecision:
    if not bound:
        return ReleaseAccountDecision(False, "RELEASE_ACCOUNT_UNBOUND", mode)
    return ReleaseAccountDecision(True, "RELEASE_BROKER_VERIFIED", mode)
