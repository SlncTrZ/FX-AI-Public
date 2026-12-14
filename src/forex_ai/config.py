from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from forex_ai.risk.profile import RiskProfile

def resolve_project_root() -> Path:
    if override := os.getenv("FOREX_AI_PROJECT_ROOT"):
        return Path(override).expanduser()
    source = Path(__file__).resolve().parents[2]
    markers = ("deploy/strategy-package-pins.json", "config/app.yaml", "pyproject.toml")
    for root in (source, Path.cwd(), Path.home() / "apps/forex-ai/current"):
        if any((root / marker).is_file() for marker in markers):
            return root
    return source


PROJECT_ROOT = resolve_project_root()
DEFAULT_TRADING_SYMBOLS = ("XAUUSD", "EURUSD")


def _default_config_path(filename: str) -> Path:
    config_dir = os.getenv("FOREX_AI_CONFIG_DIR")
    if config_dir:
        return Path(config_dir).expanduser() / filename
    project_root = os.getenv("FOREX_AI_PROJECT_ROOT")
    candidates: list[Path] = []
    if project_root:
        candidates.append(Path(project_root).expanduser() / "config" / filename)
    candidates.extend([
        PROJECT_ROOT / "config" / filename,
        Path.cwd() / "config" / filename,
        Path.home() / "apps" / "forex-ai" / "current" / "config" / filename,
        Path(sys.prefix) / "share" / "forex-ai" / "config" / filename,
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def resolve_config_path(filename: str, *, path=None, env_var: str | None = None) -> Path:
    """Explicit selection never falls back; shared installed/dev defaults otherwise."""
    import sys
    if path is not None:
        return Path(path).expanduser()
    selected = os.getenv(env_var) if env_var else None
    if selected:
        return Path(selected).expanduser()
    if os.getenv("FOREX_AI_CONFIG_DIR"):
        return _default_config_path(filename)
    if os.getenv("FOREX_AI_PROJECT_ROOT"):
        return Path(os.environ["FOREX_AI_PROJECT_ROOT"]).expanduser() / "config" / filename
    persistent = Path.home() / ".config" / "forex-ai" / filename
    if persistent.is_file():
        return persistent
    candidate = _default_config_path(filename)
    if candidate.is_file():
        return candidate
    # setuptools data-files are installed relative to this interpreter's prefix.
    packaged = Path(sys.prefix) / "share" / "forex-ai" / "config" / filename
    if packaged.is_file():
        return packaged
    raise FileNotFoundError(f"Configuration not found: {filename}; set an explicit config path")


def load_observation_config(path=None) -> dict:
    import json
    selected = resolve_config_path("observation-worker.json", path=path,
                                   env_var="FOREX_AI_OBSERVATION_CONFIG")
    settings = json.loads(selected.read_text())
    required = {"schema_version", "periodic_seconds", "lease_seconds", "max_attempts",
                "retry_seconds", "batch_size", "idle_seconds"}
    if (not isinstance(settings, dict) or set(settings) != required
            or type(settings["schema_version"]) is not int or settings["schema_version"] != 1
            or any(type(settings[k]) is not int or settings[k] < 1
                   for k in required - {"schema_version"})):
        raise ValueError("INVALID_OBSERVATION_CONFIG")
    return settings


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str
    symbols: tuple[str, ...]
    db_path: Path
    log_dir: Path
    poll_seconds: int
    mt5_host: str
    mt5_port: int
    mt5_ui_host: str
    mt5_ui_port: int
    mt5_engine: str


def _load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping in {path}")
    return data


def _resolve_path(value: str) -> Path:
    """Expand `~` and environment variables, then return an absolute Path.

    Keeps runtime paths portable across hosts instead of baking in a specific
    user home directory.
    """
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


def load_runtime_config(path: Path | None = None) -> RuntimeConfig:
    raw = _load_yaml(resolve_config_path("app.yaml", path=path))
    runtime = raw.get("runtime", {})
    mt5 = raw.get("mt5", {})
    # Legacy mode is accepted for compatibility but never determines MT5 account type.
    mode = os.getenv("FOREX_AI_MODE", raw.get("mode", "OBSERVE")).upper()
    if mode not in {
        "TRADING", "OBSERVE", "SHADOW", "DEMO", "LIVE_CANARY", "GUARDED_LIVE", "LIVE_EXPERIMENT",
        "CENT_GUARDED", "CENT_EXPERIMENT",
    }:
        raise ValueError(f"Unsupported FOREX_AI_MODE={mode}")

    db_path = _resolve_path(os.getenv("FOREX_AI_DB_PATH", runtime.get("db_path", "~/.local/share/forex-ai/forex.db")))
    log_dir = _resolve_path(os.getenv("FOREX_AI_LOG_DIR", runtime.get("log_dir", "~/.local/state/forex-ai/logs")))
    symbols_env = os.getenv("FOREX_AI_SYMBOLS")
    symbols = tuple(item.strip() for item in symbols_env.split(",") if item.strip()) if symbols_env else tuple(raw.get("symbols", list(DEFAULT_TRADING_SYMBOLS)))
    if not symbols:
        raise ValueError("At least one trading symbol is required")
    invalid = tuple(symbol for symbol in symbols if not symbol or len(symbol) > 64 or any(ch.isspace() for ch in symbol))
    if invalid:
        raise ValueError(f"Invalid trading symbols: {invalid}")
    if len(set(symbols)) != len(symbols):
        raise ValueError("Trading symbols must be unique")
    return RuntimeConfig(
        mode=mode,
        symbols=symbols,
        db_path=db_path,
        log_dir=log_dir,
        poll_seconds=int(os.getenv("FOREX_AI_POLL_SECONDS", str(runtime.get("poll_seconds", 5)))),
        mt5_host=os.getenv("MT5_HOST", str(mt5.get("host", "127.0.0.1"))),
        mt5_port=int(os.getenv("MT5_PORT", str(mt5.get("port", 18812)))),
        mt5_ui_host=os.getenv("MT5_UI_HOST", str(mt5.get("ui_host", "127.0.0.1"))),
        mt5_ui_port=int(os.getenv("MT5_UI_PORT", str(mt5.get("ui_port", 8080)))),
        mt5_engine=os.getenv("MT5_ENGINE", str(mt5.get("engine", "docker"))),
    )


def load_risk_config(path: Path | None = None) -> dict[str, Any]:
    return _load_yaml(resolve_config_path("risk.yaml", path=path))


def load_risk_profile(path: Path | None = None, symbol: str | None = None, *,
                      canonical_symbol: str | None = None) -> RiskProfile:
    """Load the explicit V1 RiskProfile; no live-capable defaults are invented."""
    return resolve_risk_profile(
        _load_yaml(resolve_config_path("risk.yaml", path=path)),
        symbol=symbol, canonical_symbol=canonical_symbol,
    )


def resolve_risk_profile(raw: dict[str, Any], *, symbol: str | None = None,
                         canonical_symbol: str | None = None) -> RiskProfile:
    """Validate a risk document using the worker's account and symbol rules."""
    from forex_ai.risk.profile import RiskProfile

    profile = raw.get("profile")
    if not isinstance(profile, dict):
        raise ValueError("risk profile is missing; execution remains disarmed")
    profile_dict = dict(profile)
    if symbol:
        from decimal import Decimal
        from forex_ai.risk.portfolio_arbiter import normalize_symbol
        configured = raw.get("symbol_overrides", {})
        if configured is None:
            configured = {}
        if not isinstance(configured, dict):
            raise ValueError("INVALID_SYMBOL_RISK_OVERRIDES")
        canonical = normalize_symbol(canonical_symbol or symbol)
        canonical_overrides = configured.get(canonical)
        symbol_overrides = configured.get(symbol)
        if any(value is not None and not isinstance(value, dict) for value in (canonical_overrides, symbol_overrides)):
            raise ValueError("INVALID_SYMBOL_RISK_OVERRIDES")
        overrides = {**(canonical_overrides or {}), **(symbol_overrides or {})}
        account_fields = {"max_total_open_risk_pct", "max_total_open_risk_amount", "max_active_orders",
            "daily_loss_limit_pct", "daily_loss_limit_amount", "weekly_loss_limit_pct", "weekly_loss_limit_amount",
            "max_drawdown_pct", "max_drawdown_amount", "max_correlated_risk_pct", "enabled", "kill_switch",
            "initial_deposit_v0", "sizing_policy_fingerprint"}
        for key, value in overrides.items():
            if key in account_fields and value != profile_dict.get(key):
                raise ValueError("SYMBOL_OVERRIDE_CANNOT_CHANGE_ACCOUNT_POLICY")
            if key in {"max_risk_per_trade_pct", "max_risk_per_trade_amount"}:
                cap = profile_dict.get(key)
                if cap is not None and (value is None or Decimal(str(value)) > Decimal(str(cap))):
                    raise ValueError("SYMBOL_OVERRIDE_EXCEEDS_ACCOUNT_CAP")
        profile_dict.update({k: v for k, v in overrides.items() if v is not None})
    return RiskProfile.model_validate(profile_dict)



def load_fixed_lot() -> str | None:
    raw = os.getenv("FOREX_AI_FIXED_LOT")
    return raw.strip() if raw is not None and raw.strip() else None


EXECUTION_SWITCH_FILENAME = "execution-switch.json"
_EXECUTION_SWITCH_FIELDS = {"schema_version", "enabled", "updated_at_utc", "actor"}


def execution_switch_path(config_dir: Path | str | None = None, *,
                          risk_path: Path | str | None = None) -> Path:
    """Owner override lives next to the selected config, never inside a package."""
    if risk_path is not None:
        return Path(risk_path).expanduser().parent / EXECUTION_SWITCH_FILENAME
    if config_dir is not None:
        return Path(config_dir).expanduser() / EXECUTION_SWITCH_FILENAME
    selected = os.getenv("FOREX_AI_CONFIG_DIR")
    base = Path(selected).expanduser() if selected else Path.home() / ".config" / "forex-ai"
    return base / EXECUTION_SWITCH_FILENAME


def read_execution_switch(config_dir: Path | str | None = None, *,
                          risk_path: Path | str | None = None) -> dict:
    """Return the Owner override state; an unreadable/invalid file fails closed."""
    path = execution_switch_path(config_dir, risk_path=risk_path)
    base = {"present": False, "valid": False, "enabled": None,
            "reason": None, "path": str(path)}
    if path.is_symlink() or (path.exists() and not path.is_file()):
        # Present but not a regular file is unusable evidence, not absence:
        # falling back to env/YAML would silently discard the Owner's fence.
        return {**base, "present": True, "enabled": False,
                "reason": "EXECUTION_SWITCH_INVALID"}
    if not path.exists():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {**base, "present": True, "enabled": False,
                "reason": "EXECUTION_SWITCH_INVALID"}
    if (not isinstance(raw, dict) or set(raw) != _EXECUTION_SWITCH_FIELDS
            or type(raw.get("schema_version")) is not int or raw["schema_version"] != 1
            or type(raw.get("enabled")) is not bool
            or not isinstance(raw.get("updated_at_utc"), str)
            or not isinstance(raw.get("actor"), str) or not raw["actor"].strip()):
        return {**base, "present": True, "enabled": False,
                "reason": "EXECUTION_SWITCH_INVALID"}
    return {**base, "present": True, "valid": True, "enabled": raw["enabled"],
            "updated_at_utc": raw["updated_at_utc"], "actor": raw["actor"]}


def execution_switch_status(path: Path | None = None) -> dict:
    """Effective permission with rejected precedence: override > env > risk.yaml."""
    override = read_execution_switch(risk_path=path)
    env_raw = os.getenv("FOREX_AI_EXECUTION_ENABLED")
    yaml_value = load_risk_config(path).get("execution_enabled", False)
    yaml_enabled = bool(yaml_value) if type(yaml_value) is bool else False
    yaml_valid = type(yaml_value) is bool
    env_enabled = (env_raw.strip().lower() in {"1", "true", "yes", "on"}
                   if env_raw is not None else None)
    if override["present"]:
        enabled = bool(override["enabled"])
        source = "OVERRIDE" if override["valid"] else "OVERRIDE_INVALID"
    elif env_raw is not None:
        enabled, source = bool(env_enabled), "ENV"
    else:
        enabled, source = yaml_enabled, "CONFIG"
    warnings = []
    if not yaml_valid:
        warnings.append("EXECUTION_CONFIG_INVALID")
    if env_raw is not None and env_enabled is not None and env_enabled != yaml_enabled:
        warnings.append("ENV_OVERRIDES_CONFIG")
    if override["present"] and not override["valid"]:
        warnings.append("EXECUTION_OVERRIDE_INVALID")
    return {
        "enabled": enabled,
        "source": source,
        "env_present": env_raw is not None,
        "env_enabled": env_enabled,
        "config_enabled": yaml_enabled if yaml_valid else None,
        "override_present": override["present"],
        "override_valid": override["valid"],
        "override_enabled": override["enabled"],
        "override_reason": override["reason"],
        "override_updated_at_utc": override.get("updated_at_utc"),
        "warnings": warnings,
    }


def load_execution_enabled(path: Path | None = None) -> bool:
    status = execution_switch_status(path)
    if status["source"] == "CONFIG" and status["config_enabled"] is None:
        # Preserve the explicit invalid-config contract when YAML is the source;
        # an Owner override or env still takes precedence and needs no YAML edit.
        raise ValueError("INVALID_EXECUTION_PERMISSION")
    return bool(status["enabled"])


def load_reduce_only_enabled(path: Path | None = None) -> bool:
    """Separate explicit protection permission; it can never authorize new entries."""
    raw = os.getenv("FOREX_AI_REDUCE_ONLY_ENABLED")
    if raw is not None:
        if raw.strip().lower() not in {"0", "1", "false", "true", "no", "yes", "off", "on"}:
            raise ValueError("INVALID_REDUCE_ONLY_PERMISSION")
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    value = load_risk_config(path).get("reduce_only_enabled", False)
    if type(value) is not bool:
        raise ValueError("INVALID_REDUCE_ONLY_PERMISSION")
    return value


def load_llm_config(path: Path | None = None) -> dict[str, Any]:
    return _load_yaml(resolve_config_path("llm.yaml", path=path))
