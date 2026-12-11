"""Owner-configured research pacing; never imported by broker admission."""
from dataclasses import dataclass
import math
import os
@dataclass(frozen=True)
class ResearchPolicy:
    retry_seconds: float = .5
    confidence_floor: float = .75
    observation_ttl_seconds: float = 120
    regime_refresh_seconds: float = 5
    @classmethod
    def from_environment(cls):
        def _get(decision_key: str, d3_key: str, default: str) -> str:
            val = os.getenv(decision_key)
            if val is not None and val != "":
                return val
            return os.getenv(d3_key, default)

        values = {
            "retry_seconds": float(_get("FOREX_AI_DECISION_RETRY_SECONDS", "FOREX_AI_D3_RETRY_SECONDS", ".5")),
            "confidence_floor": float(_get("FOREX_AI_DECISION_CONFIDENCE_FLOOR", "FOREX_AI_D3_CONFIDENCE_FLOOR", ".75")),
            "observation_ttl_seconds": float(_get("FOREX_AI_DECISION_OBSERVATION_TTL_SECONDS", "FOREX_AI_D3_OBSERVATION_TTL_SECONDS", "120")),
            "regime_refresh_seconds": float(_get("FOREX_AI_DECISION_REGIME_REFRESH_SECONDS", "FOREX_AI_D3_REGIME_REFRESH_SECONDS", "5")),
        }
        if any(not math.isfinite(v) for v in values.values()) or not .5 <= values["retry_seconds"] <= 60 or not 0 < values["confidence_floor"] <= 1 or not 30 <= values["observation_ttl_seconds"] <= 600 or not .5 <= values["regime_refresh_seconds"] <= 60:
            raise ValueError("INVALID_RESEARCH_POLICY")
        return cls(**values)
