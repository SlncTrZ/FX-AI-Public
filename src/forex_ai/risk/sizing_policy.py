"""Versioned account-Level risk bands; strategy opt-in, not a second shared financial veto."""
from forex_ai.config import resolve_config_path
from decimal import Decimal
import os, json, hashlib
from pydantic import BaseModel, ConfigDict, Field, model_validator

class Band(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_level: int | None
    risk_fraction: Decimal = Field(gt=0, le=1)

    @model_validator(mode="after")
    def validate_finite(self):
        if not self.risk_fraction.is_finite():
            raise ValueError("risk_fraction must be finite")
        return self

class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_risk_per_trade_pct: Decimal | None = Field(default=None, gt=0, le=100)
    max_total_open_risk_pct: Decimal | None = Field(default=None, gt=0, le=100)
    max_drawdown_pct: Decimal | None = Field(default=None, gt=0, le=100)
    max_active_orders: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_finite(self):
        for val in (self.max_risk_per_trade_pct, self.max_total_open_risk_pct, self.max_drawdown_pct):
            if val is not None and not val.is_finite():
                raise ValueError("limits values must be finite")
        return self

class SizingPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: int
    growth_factor: Decimal = Field(gt=1)
    decline_factor: Decimal = Field(gt=0, lt=1)
    hysteresis_pct: Decimal = Field(ge=0, lt=1)
    bands: tuple[Band, ...]
    profiles: dict[str, Limits]

    @model_validator(mode="after")
    def validate_policy(self):
        if self.schema_version != 1:
            raise ValueError("unsupported sizing schema")
        for val in (self.growth_factor, self.decline_factor, self.hysteresis_pct):
            if not val.is_finite():
                raise ValueError("policy factors must be finite")
        ends=[b.max_level for b in self.bands]
        if not ends or ends[-1] is not None or any(x is None for x in ends[:-1]):
            raise ValueError("bands must end in one unbounded band")
        if ends[:-1] != sorted(set(ends[:-1])):
            raise ValueError("band boundaries must strictly increase")
        return self

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"),sort_keys=True,separators=(",",":")).encode()).hexdigest()

    def snapshot(self) -> "SizingPolicy":
        """Return an immutable snapshot of this policy."""
        return self

def load_sizing_policy(path=None):
    if isinstance(path, SizingPolicy):
        return path
    selected = resolve_config_path("sizing-policy.json", path=path,
                                   env_var="FOREX_AI_SIZING_POLICY_PATH")
    return SizingPolicy.model_validate(json.loads(selected.read_text()))

def load_sizing_profile(policy=None, name=None):
    policy=policy or load_sizing_policy()
    name=name or os.environ.get("FOREX_AI_RESEARCH_RISK_PROFILE","LEVEL_COMPOUND")
    if name not in policy.profiles:
        raise ValueError("unknown sizing profile: "+name)
    return name, policy.profiles[name]
