"""Owner-only first-run configuration and account binding.

A broker session is an optional adapter: settings/console stay available
without MT5. All UI-configurable values are allowlisted, non-secret, CAS-guarded
and validated before persistence. No credential values are returned over HTTP.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Mapping

import yaml

from forex_ai.config import load_runtime_config, resolve_risk_profile
from forex_ai.execution.locking import file_lock

UTC = timezone.utc
RISK_FIELDS = {
    "max_risk_per_trade_pct": ("decimal", "Account equity budget per trade; percentage sizing leaves 5% headroom", "profile"),
    "max_total_open_risk_pct": ("decimal", "Monitor total portfolio risk", "profile"),
    "max_correlated_risk_pct": ("decimal", "Monitor correlated exposure", "profile"),
    "max_active_orders": ("int", "Legacy non-strategy-owned order cap", "profile"),
    "daily_loss_limit_pct": ("decimal", "Monitor daily drawdown", "profile"),
    "weekly_loss_limit_pct": ("decimal", "Monitor weekly drawdown", "profile"),
    "max_drawdown_pct": ("decimal", "Monitor account drawdown", "profile"),
    "min_margin_reserve_pct": ("decimal", "Mandatory broker margin reserve", "profile"),
    "max_tick_age_seconds": ("int", "Broker data freshness", "profile"),
    "max_spread_points": ("int", "Broker spread validity", "profile"),
    "max_slippage_points": ("int", "Broker slippage", "profile"),
}
DECISION_FIELDS = {
    "enabled": ("bool", "Allow provider decisions", "root"),
    "model": ("model", "Decision model name", "root"),
    "thinking.enabled": ("bool", "Model reasoning mode", "root"),
    "invocation.max_calls_per_day": ("unlimited_int", "Maximum model calls per day (null means unlimited)", "root"),
    "invocation.max_cost_usd_per_day": ("unlimited_decimal", "Maximum model spend (USD; null means unlimited)", "root"),
}
NOTIFICATION_FIELDS = {
    "notify_user_id": ("recipient", "Telegram recipient user ID", "notifications"),
    "notify_channel_id": ("recipient_optional", "Optional Telegram channel ID", "notifications"),
}
LEVEL_FIELDS = {
    "bands": ("bands", "Audited Level thresholds; risk_fraction is a decimal fraction (0.001 = 0.1%)", "root"),
}
SECTIONS = {
    "risk": ("risk.yaml", RISK_FIELDS),
    "decision": ("llm.yaml", DECISION_FIELDS),
    "notifications": ("app.yaml", NOTIFICATION_FIELDS),
    "level": ("sizing-policy.json", LEVEL_FIELDS),
}
FORBIDDEN_KEYS = re.compile(r"^(password|passphrase|secret|access_token|refresh_token|auth_token|api[_-]?key|api[_-]?hash|credential|private[_-]?key|bot_token)$", re.I)
HEX = re.compile(r"[a-f0-9]{64}")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}")
RECIPIENT = re.compile(r"-?[0-9]{1,20}")


class SetupDenied(ValueError):
    def __init__(self, reason: str, status: int = 400, *, details: dict[str, Any] | None = None):
        super().__init__(reason)
        self.reason, self.status = reason, status
        self.details = details or {}


def _root(config_dir: Path | None = None) -> Path:
    if config_dir is not None:
        return Path(config_dir).expanduser()
    return Path(os.environ.get("FOREX_AI_CONFIG_DIR", Path.home() / ".config/forex-ai")).expanduser()


def _path(section: str, config_dir: Path | None) -> Path:
    if section not in SECTIONS:
        raise SetupDenied("SETTINGS_SECTION_UNKNOWN")
    return _root(config_dir) / SECTIONS[section][0]


def _read_yaml(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise SetupDenied("SETTINGS_CONFIG_MISSING", 409)
    try:
        contents = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise SetupDenied("SETTINGS_CONFIG_UNREADABLE", 409) from exc
    if not isinstance(contents, dict):
        raise SetupDenied("SETTINGS_CONFIG_INVALID", 409)
    return contents


def _read_document(path: Path, section: str) -> dict[str, Any]:
    """Same trusted config root; JSON for Level and YAML for the other sections."""
    if section != "level":
        return _read_yaml(path)
    if path.is_symlink() or not path.is_file():
        raise SetupDenied("SETTINGS_CONFIG_MISSING", 409)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise SetupDenied("SETTINGS_CONFIG_UNREADABLE", 409) from exc
    if not isinstance(raw, dict):
        raise SetupDenied("SETTINGS_CONFIG_INVALID", 409)
    return raw


def _normalize_level_bands(value: Any) -> list[dict[str, Any]]:
    """Exact decimal fractions, bounded range and schema; no JS float rounding."""
    if not isinstance(value, list) or not 2 <= len(value) <= 64:
        raise SetupDenied("LEVEL_BANDS_INVALID")
    normalized: list[dict[str, Any]] = []
    for band in value:
        if not isinstance(band, dict) or set(band) != {"max_level", "risk_fraction"}:
            raise SetupDenied("LEVEL_BAND_FIELDS_INVALID")
        maximum = band["max_level"]
        if maximum is not None and (type(maximum) is not int or abs(maximum) > 100000):
            raise SetupDenied("LEVEL_BOUNDARY_INVALID")
        fraction = band["risk_fraction"]
        if not isinstance(fraction, str) or not re.fullmatch(r"(?:0|1)(?:\.[0-9]{1,16})?", fraction):
            raise SetupDenied("LEVEL_RISK_FRACTION_INVALID")
        decimal = Decimal(fraction)
        if not decimal.is_finite() or not 0 < decimal <= 1:
            raise SetupDenied("LEVEL_RISK_FRACTION_INVALID")
        normalized.append({"max_level": maximum, "risk_fraction": str(decimal)})
    return normalized


def _fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dig(data: dict, key: str, section: str) -> Any:
    if section == "risk":
        return (data.get("profile") or {}).get(key)
    if section == "notifications":
        return (data.get("notifications") or {}).get(key, "")
    out: Any = data
    for part in key.split("."):
        out = out.get(part) if isinstance(out, dict) else None
    return out


def _assign(data: dict, key: str, section: str, value: Any) -> None:
    if section == "risk":
        data.setdefault("profile", {})[key] = value
    elif section == "notifications":
        data.setdefault("notifications", {})[key] = value
    else:
        parts = key.split(".")
        target = data
        for part in parts[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                raise SetupDenied("SETTINGS_NESTED_CONFIG_INVALID")
        target[parts[-1]] = value


def _validate_field(kind: str, value: Any) -> Any:
    if kind in ("unlimited_int", "unlimited_decimal"):
        if value is None:
            return None
        kind = "int" if kind == "unlimited_int" else "decimal"
    if kind == "bool":
        if type(value) is not bool:
            raise SetupDenied("SETTINGS_EXPECTED_BOOLEAN")
        return value
    if kind == "int":
        if type(value) is not int or not 0 <= value <= 100000:
            raise SetupDenied("SETTINGS_EXPECTED_INTEGER")
        return value
    if kind == "decimal":
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise SetupDenied("SETTINGS_EXPECTED_DECIMAL")
        try:
            parsed = Decimal(str(value))
        except InvalidOperation as exc:
            raise SetupDenied("SETTINGS_EXPECTED_DECIMAL") from exc
        if not parsed.is_finite() or not 0 <= parsed <= 100000:
            raise SetupDenied("SETTINGS_DECIMAL_OUT_OF_RANGE")
        # Keep arbitrary-precision decimal text; YAML float serialization can
        # round 0.05% / future micro-risk bands or monetary budgets.
        return str(parsed)
    if kind == "model":
        if not isinstance(value, str) or not MODEL.fullmatch(value):
            raise SetupDenied("SETTINGS_MODEL_INVALID")
        return value
    if kind in ("recipient", "recipient_optional"):
        if kind == "recipient_optional" and value in ("", None):
            return ""
        if (isinstance(value, bool) or not isinstance(value, (int, str))
                or not RECIPIENT.fullmatch(str(value)) or int(value) == 0):
            raise SetupDenied("SETTINGS_RECIPIENT_INVALID")
        return str(value)
    raise SetupDenied("SETTINGS_FIELD_TYPE_UNSUPPORTED")


def _contains_credentials(node: Any) -> bool:
    if isinstance(node, dict):
        return any(FORBIDDEN_KEYS.search(str(k)) or _contains_credentials(v)
                   for k, v in node.items())
    if isinstance(node, list):
        return any(_contains_credentials(item) for item in node)
    return False


def _telegram_status(config_dir: Path) -> dict[str, bool]:
    """Read credential presence only; never expose bytes, masks or values."""
    path = config_dir / "telegram.env"
    configured = {"api_id_set": False, "api_hash_set": False, "session_present": False}
    if path.is_file() and not path.is_symlink():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            name, val = line.partition("=")[::2]
            if name.strip() == "TELEGRAM_API_ID" and val.strip():
                configured["api_id_set"] = True
            if name.strip() == "TELEGRAM_API_HASH" and val.strip():
                configured["api_hash_set"] = True
    configured["api_id_set"] |= bool(os.getenv("TELEGRAM_API_ID"))
    configured["api_hash_set"] |= bool(os.getenv("TELEGRAM_API_HASH"))
    configured["session_present"] = (config_dir / "telegram_news.session").is_file()
    from forex_ai.notifications.bot_api import read_bot_status
    bot = read_bot_status(config_dir)
    configured["bot_token_set"] = bot.bot_token_set
    configured["bot_chat_id_set"] = bot.chat_id_set
    configured["bot_ready"] = bot.ready
    return configured


def read_owner_setup(*, config_dir: Path | None = None, db_path: Path | None = None) -> dict:
    """Independent Core/Broker/Trading readiness; no MT5 connection required."""
    base = _root(config_dir)
    result: dict[str, Any] = {"schema_version": 1, "sections": {}, "secrets": _telegram_status(base)}
    for section, (filename, fields) in SECTIONS.items():
        path = base / filename
        try:
            doc = _read_document(path, section)
            if section == "level":
                from forex_ai.risk.sizing_policy import SizingPolicy
                try:
                    SizingPolicy.model_validate(doc)
                except (ValueError, TypeError) as exc:
                    raise SetupDenied("SETTINGS_CONFIG_INVALID", 409) from exc
            exposed = {key: _dig(doc, key, section) for key in fields}
            result["sections"][section] = {
                "status": "AVAILABLE",
                "revision": _fingerprint(path),
                "fields": exposed,
                "descriptions": {key: description for key, (_, description, _) in fields.items()},
            }
        except SetupDenied as exc:
            result["sections"][section] = {"status": exc.reason, "revision": None, "fields": {}}
    db = Path(db_path) if db_path is not None else base.parent.parent / ".local/share/forex-ai/forex.db"
    if db_path is None:
        try:
            db = load_runtime_config().db_path
        except (ValueError, OSError):
            pass
    core = all(result["sections"][part]["status"] == "AVAILABLE" for part in SECTIONS)
    control_state = "NOT_PROVISIONED"
    if db.is_file():
        try:
            from forex_ai.journal.integration_repository import load_trading_control
            state = load_trading_control(db)
            control_state = ("CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED"
                             if state.armed else "DISARMED")
        except Exception:
            # Cannot infer safety from an unreadable or corrupt journal.
            control_state = "CONTROL_STATE_UNAVAILABLE"
    result["readiness"] = {
        "core_config": "READY" if core else "SETUP_REQUIRED",
        "journal": "READY" if db.is_file() else "SETUP_REQUIRED",
        "broker": "NOT_CHECKED",
        "trading": control_state,
    }
    return result


def apply_owner_settings(
    request: Mapping[str, Any], *, config_dir: Path | None = None, db_path: Path | None = None,
) -> dict:
    """CAS write of allowlisted non-secret values, only when trading is disarmed."""
    if not isinstance(request, Mapping) or set(request) != {"section", "expected_revision", "changes"}:
        raise SetupDenied("SETTINGS_REQUEST_INVALID")
    section, revision, changes = request["section"], request["expected_revision"], request["changes"]
    if not isinstance(section, str) or section not in SECTIONS:
        raise SetupDenied("SETTINGS_SECTION_UNKNOWN")
    if not isinstance(revision, str) or not HEX.fullmatch(revision):
        raise SetupDenied("SETTINGS_REVISION_REQUIRED", 409)
    specs = SECTIONS[section][1]
    if (not isinstance(changes, dict) or not 1 <= len(changes) <= len(specs)
            or any(key not in specs for key in changes)):
        raise SetupDenied("SETTINGS_FIELD_NOT_ALLOWED")
    parsed = {key: (_normalize_level_bands(val) if section == "level" else
                    _validate_field(specs[key][0], val)) for key, val in changes.items()}
    path = _path(section, config_dir)
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise SetupDenied("SETTINGS_CONFIG_ROOT_INVALID", 409)
    from forex_ai.journal.integration_repository import load_trading_control
    from forex_ai.journal.db import log_audit_event
    db = Path(db_path) if db_path is not None else load_runtime_config().db_path
    if not db.is_file():
        raise SetupDenied("SETTINGS_AUDIT_DB_REQUIRED", 409)
    try:
        controls = load_trading_control(db)
    except Exception as exc:
        raise SetupDenied("SETTINGS_CONTROL_UNAVAILABLE", 409) from exc
    if controls.armed:
        raise SetupDenied("SETTINGS_DISARM_REQUIRED", 409)
    with file_lock(path.with_name(path.name + ".setup.lock"), exclusive=True, timeout_seconds=5):
        doc = _read_document(path, section)
        before = path.read_bytes()
        current = hashlib.sha256(before).hexdigest()
        if not hmac.compare_digest(current, revision):
            raise SetupDenied("SETTINGS_REVISION_CONFLICT", 409)
        if _contains_credentials(doc):
            raise SetupDenied("SETTINGS_CREDENTIAL_KEY_PRESENT", 409)
        for key, val in parsed.items():
            _assign(doc, key, section, val)
        if section == "level":
            from forex_ai.risk.sizing_policy import SizingPolicy
            try:
                SizingPolicy.model_validate(doc)
            except Exception as exc:
                raise SetupDenied("LEVEL_POLICY_INVALID") from exc
        if section == "risk":
            try:
                resolve_risk_profile(doc)
                overrides = doc.get("symbol_overrides")
                if overrides is not None:
                    if not isinstance(overrides, dict) or any(
                        not isinstance(symbol, str) or not symbol.strip() for symbol in overrides
                    ):
                        raise ValueError("INVALID_SYMBOL_RISK_OVERRIDES")
                    for symbol in overrides:
                        resolve_risk_profile(doc, symbol=symbol)
            except (ValueError, TypeError, ArithmeticError) as exc:
                if str(exc) == "SYMBOL_OVERRIDE_EXCEEDS_ACCOUNT_CAP":
                    raise SetupDenied("SETTINGS_SYMBOL_OVERRIDE_EXCEEDS_ACCOUNT_CAP") from exc
                raise SetupDenied("SETTINGS_RISK_PROFILE_INVALID") from exc
        if section == "decision":
            calls = doc.get("invocation") or {}
            # Null = unlimited; finite positive budgets remain backward compatible.
            try:
                raw_calls = calls.get("max_calls_per_day")
                raw_cost = calls.get("max_cost_usd_per_day")
                invalid = (
                    (raw_calls is not None and (type(raw_calls) is not int or raw_calls < 1))
                    or (raw_cost is not None and (
                        not Decimal(str(raw_cost)).is_finite()
                        or Decimal(str(raw_cost)) <= 0
                    ))
                )
            except (TypeError, ValueError, InvalidOperation) as exc:
                raise SetupDenied("SETTINGS_DECISION_BUDGET_INVALID") from exc
            if invalid:
                raise SetupDenied("SETTINGS_DECISION_BUDGET_INVALID")
        contents = ((json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                    if section == "level" else
                    yaml.safe_dump(doc, sort_keys=False, allow_unicode=True).encode("utf-8"))
        if len(contents) > 131072:
            raise SetupDenied("SETTINGS_CONFIG_TOO_LARGE")
        new_revision = hashlib.sha256(contents).hexdigest()
        if new_revision == revision:
            return {"status": "UNCHANGED", "section": section, "revision": revision}
        # Keep one immutable, owner-only predecessor per revision to allow rollback.
        backup = path.with_name(path.name + ".bak-" + revision[:12])
        if not backup.exists():
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(before)
                fh.flush()
                os.fsync(fh.fileno())
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".settings-", delete=False) as tmp:
            temp = Path(tmp.name)
            os.chmod(temp, 0o600)
            tmp.write(contents)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        if db.is_file():
            try:
                log_audit_event(db, event_type="OWNER_SETTINGS_UPDATED", source="owner_setup_v2", payload={
                    "section": section, "keys": sorted(parsed),
                    "before_sha256": revision, "after_sha256": new_revision,
                })
            except Exception as exc:
                # The audit is part of the settings transaction. Restore the
                # predecessor with a second atomic replace, not an in-place
                # truncation that risks a half-written configuration.
                try:
                    with NamedTemporaryFile(mode="wb", dir=path.parent,
                                            prefix=".settings-rollback-", delete=False) as rollback:
                        rollback_path = Path(rollback.name)
                        os.chmod(rollback_path, 0o600)
                        rollback.write(before)
                        rollback.flush()
                        os.fsync(rollback.fileno())
                    try:
                        os.replace(rollback_path, path)
                    finally:
                        rollback_path.unlink(missing_ok=True)
                except OSError as rollback_error:
                    raise SetupDenied("SETTINGS_ROLLBACK_FAILED", 503) from rollback_error
                raise SetupDenied("SETTINGS_AUDIT_FAILED", 503) from exc
    return {
        "status": "SAVED_RELOAD_REQUIRED", "section": section,
        "revision": new_revision, "requires_restart": (
            ["candidate-scan", "execution", "owner-dashboard"] if section == "level"
            else ["candidate-scan", "execution"] if section == "risk"
            else ["model-provider", "telegram-notifier"]
        ),
    }


def _account_data(account: Mapping) -> dict:
    from forex_ai.risk.account_guard import account_fingerprint
    cleaned = {k: account.get(k) for k in (
        "login", "server", "currency", "balance", "equity", "margin", "margin_free", "margin_level"
    )}
    try:
        equity = Decimal(str(cleaned.get("equity")))
    except (InvalidOperation, TypeError) as exc:
        raise SetupDenied("BROKER_EQUITY_INVALID", 409) from exc
    if not equity.is_finite() or equity <= 0:
        raise SetupDenied("BROKER_EQUITY_INVALID", 409)
    try:
        fingerprint = account_fingerprint(cleaned)
    except Exception as exc:
        raise SetupDenied("BROKER_IDENTITY_UNAVAILABLE", 409) from exc
    return {**cleaned, "fingerprint": fingerprint}


def _probe_mt5(client=None) -> dict:
    if client is not None:
        account = client.account_info()
        if not account:
            raise SetupDenied("MT5_ACCOUNT_UNAVAILABLE", 503)
        return _account_data(account)
    from forex_ai.mt5.client import MT5Client
    conn = MT5Client(load_runtime_config())
    if not conn.connect():
        raise SetupDenied("MT5_NOT_CONNECTED", 503)
    try:
        account = conn.account_info()
        if not account:
            raise SetupDenied("MT5_ACCOUNT_UNAVAILABLE", 503)
        return _account_data(account)
    finally:
        conn.close()


def _configured_base_symbols() -> tuple[str, ...]:
    """Return canonical symbol bases from symbols.yaml merged with core defaults."""
    bases = ["XAUUSD", "BTCUSD", "EURUSD"]
    try:
        from forex_ai.mt5.symbols import canonical_instrument
        cfg = load_runtime_config()
        for sym in getattr(cfg, "symbols", ()) or ():
            c = canonical_instrument(str(sym)) or str(sym).strip().upper()
            if c and c not in bases:
                bases.append(c)
    except Exception:
        pass
    return tuple(bases)


def _symbol_candidate_sort_key(base: str, name: str) -> tuple[int, int, int, str]:
    """Prefer exact base match, then standard alpha-only suffix (e.g. XAUUSDm), then numbered variants."""
    if name == base:
        rank = 0
    elif name.startswith(base) and not any(ch.isdigit() for ch in name[len(base):]):
        rank = 1
    else:
        rank = 2
    return (rank, len(name), name.lower(), name)


def _broker_symbol_names(conn: Any, bases: tuple[str, ...] | None = None) -> set[str] | None:
    if hasattr(conn, "symbols_get") and callable(conn.symbols_get):
        rows = conn.symbols_get()
        if rows:
            names: set[str] = set()
            for r in rows:
                name = getattr(r, "name", None) if not isinstance(r, Mapping) else r.get("name")
                if isinstance(name, str) and name.strip():
                    names.add(name.strip())
            return names
    if hasattr(conn, "symbol_candidates") and callable(conn.symbol_candidates):
        names = set()
        for base in (bases or _configured_base_symbols()):
            try:
                for item in conn.symbol_candidates(base) or ():
                    name = item.get("name") if isinstance(item, Mapping) else getattr(item, "name", item)
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip())
            except Exception:
                pass
        if names:
            return names
    return None


def _symbol_candidates_by_base(conn: Any) -> dict[str, list[str]]:
    from forex_ai.mt5.symbols import canonical_instrument
    bases = _configured_base_symbols()
    names = _broker_symbol_names(conn, bases=bases)
    if not names:
        return {}
    out: dict[str, list[str]] = {}
    for base in bases:
        matches = sorted(
            (n for n in names if n == base or canonical_instrument(n) == base),
            key=lambda n, b=base: _symbol_candidate_sort_key(b, n),
        )
        if matches:
            out[base] = matches
    return out


def _read_terminal_trade_allowed(conn: Any) -> bool | None:
    """Safely read MT5 terminal_info().trade_allowed without throwing."""
    try:
        mt5_mod = getattr(conn, "mt5", None) or getattr(conn, "_mt5", None)
        getter = getattr(conn, "terminal_info", None) or getattr(mt5_mod, "terminal_info", None)
        if callable(getter):
            info = getter()
            if info is not None:
                val = info.get("trade_allowed") if isinstance(info, Mapping) else getattr(info, "trade_allowed", None)
                if isinstance(val, bool):
                    return val
    except Exception:
        pass
    return None


def _toggle_mt5_algo_trading_window(*, toggle_fn: Callable[[], None] | None = None) -> None:
    """Send Ctrl+E to the active MT5 window inside forex-mt5 container."""
    if toggle_fn is not None:
        toggle_fn()
        return
    if not _is_windows() and shutil.which("docker"):
        cmd = (
            'WID=$(xdotool search --onlyvisible --class "terminal64.exe" 2>/dev/null | head -n1); '
            '[ -z "$WID" ] && WID=$(xdotool search --onlyvisible --name "MetaTrader|MT5|Demo Account|Real Account|Exness" 2>/dev/null | head -n1); '
            '[ -z "$WID" ] && WID=$(xdotool search --onlyvisible --name "." 2>/dev/null | head -n1); '
            '[ -n "$WID" ] && xdotool windowfocus "$WID" && xdotool key --clearmodifiers ctrl+e'
        )
        subprocess.run(
            ["docker", "exec", "-e", "DISPLAY=:0", "forex-mt5", "sh", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )


def _ensure_mt5_algo_trading(conn: Any, *, enable_fn: Callable[[], None] | None = None) -> bool | None:
    """Ensure MT5 terminal Algo Trading is ON after bind/switch; returns observed state."""
    current = _read_terminal_trade_allowed(conn)
    if current is not False:
        return current
    try:
        _toggle_mt5_algo_trading_window(toggle_fn=enable_fn)
        import time
        time.sleep(0.6)
    except Exception:
        pass
    return _read_terminal_trade_allowed(conn)


def set_mt5_algo_trading_from_owner(
    request: Mapping[str, Any] | None,
    *,
    client=None,
    toggle_fn: Callable[[], None] | None = None,
) -> dict:
    """Toggle MT5 terminal Algo Trading ON/OFF on owner request and verify resulting state."""
    req = request if isinstance(request, Mapping) else {}
    desired = req.get("enabled")
    if not isinstance(desired, bool):
        raise SetupDenied("ALGO_TRADING_TARGET_REQUIRED", 400)
    conn = client
    own_conn = False
    if conn is None:
        from forex_ai.mt5.client import MT5Client
        conn = MT5Client(load_runtime_config())
        if not conn.connect():
            raise SetupDenied("MT5_NOT_CONNECTED", 503)
        own_conn = True
    try:
        current = _read_terminal_trade_allowed(conn)
        if current is None:
            raise SetupDenied("MT5_TERMINAL_INFO_UNAVAILABLE", 503)
        if current == desired:
            return {"algo_trading": current, "changed": False}
        _toggle_mt5_algo_trading_window(toggle_fn=toggle_fn)
        import time
        time.sleep(0.6)
        after = _read_terminal_trade_allowed(conn)
        if after != desired:
            raise SetupDenied("MT5_ALGO_TRADING_TOGGLE_FAILED", 409)
        return {"algo_trading": after, "changed": True}
    finally:
        if own_conn:
            conn.close()


def preview_mt5_binding(*, client=None) -> dict:
    """Read-only, deliberate MT5 session probe. No terminal credentials used."""
    conn = client
    own_conn = False
    if conn is None:
        from forex_ai.mt5.client import MT5Client
        conn = MT5Client(load_runtime_config())
        if not conn.connect():
            raise SetupDenied("MT5_NOT_CONNECTED", 503)
        own_conn = True
    try:
        account = _probe_mt5(conn)
        symbol_candidates = _symbol_candidates_by_base(conn)
        algo_trading = _read_terminal_trade_allowed(conn)
    finally:
        if own_conn:
            conn.close()
    current_bound: str | None = None
    try:
        from forex_ai.risk.account_guard import DEFAULT_FINGERPRINT_PATH, load_bound_fingerprint
        current_bound = load_bound_fingerprint(DEFAULT_FINGERPRINT_PATH)
    except Exception:
        current_bound = None
    return {
        "status": "PREVIEW_ONLY", "fingerprint": account["fingerprint"],
        "current_bound_fingerprint": current_bound,
        "symbol_candidates": symbol_candidates,
        "algo_trading": algo_trading,
        "identity": {key: account[key] for key in ("login", "server", "currency")},
        "equity": str(account["equity"]), "persisted": False,
    }


def _default_mt5_login(login_id: int, password: str, server: str) -> tuple[bool, Any]:
    import rpyc
    cfg = load_runtime_config()
    conn = rpyc.classic.connect(cfg.mt5_host, cfg.mt5_port)
    try:
        mt5 = conn.modules.MetaTrader5
        init_ok = bool(mt5.initialize(login=login_id, password=password, server=server))
        if not init_ok:
            return False, mt5.last_error()
        ai = mt5.account_info()
        if ai is None or int(ai.login) != login_id:
            login_ok = bool(mt5.login(login_id, password=password, server=server))
            if not login_ok:
                return False, mt5.last_error()
        return True, None
    finally:
        conn.close()


def login_mt5_account(
    request: Mapping[str, Any],
    *,
    db_path: Path | None = None,
    login_fn=None,
    client=None,
) -> dict:
    """Owner-only explicit MT5 terminal login. Never persists or logs passwords."""
    if not isinstance(request, Mapping):
        raise SetupDenied("MT5_LOGIN_INVALID_REQUEST", 400)
    if db_path is not None and db_path.is_file():
        from forex_ai.dashboard.control import load_trading_control
        if load_trading_control(db_path).armed:
            raise SetupDenied("ARMED_SWITCH_BLOCKED", 409)

    raw_server = request.get("server")
    raw_login = request.get("login")
    raw_password = request.get("password")

    if not isinstance(raw_server, str) or not raw_server.strip():
        raise SetupDenied("MT5_SERVER_REQUIRED", 400)
    server = raw_server.strip()
    if len(server) > 128 or any(ch in server for ch in ("\r", "\n", "\x00")):
        raise SetupDenied("MT5_SERVER_INVALID", 400)

    if isinstance(raw_login, bool):
        raise SetupDenied("MT5_LOGIN_INVALID", 400)
    if isinstance(raw_login, int):
        login_id = raw_login
    elif isinstance(raw_login, str) and raw_login.strip().isdigit():
        login_id = int(raw_login.strip())
    else:
        raise SetupDenied("MT5_LOGIN_INVALID", 400)
    if not 1 <= login_id <= (2**63 - 1):
        raise SetupDenied("MT5_LOGIN_INVALID", 400)

    if not isinstance(raw_password, str) or not raw_password:
        raise SetupDenied("MT5_PASSWORD_REQUIRED", 400)
    if len(raw_password) > 256 or "\x00" in raw_password:
        raise SetupDenied("MT5_PASSWORD_INVALID", 400)

    fn = login_fn or _default_mt5_login
    try:
        ok, err = fn(login_id, raw_password, server)
    except SetupDenied:
        raise
    except Exception as exc:
        raise SetupDenied(f"MT5_LOGIN_FAILED:{type(exc).__name__}", 502) from exc
    if not ok:
        code = err[0] if isinstance(err, (tuple, list)) and err else (err if err is not None else "UNKNOWN")
        raise SetupDenied(f"MT5_LOGIN_FAILED:{code}", 502)

    if db_path is not None and db_path.is_file():
        from forex_ai.journal.db import log_audit_event
        log_audit_event(
            db_path,
            event_type="OPERATOR_MT5_LOGIN",
            source="dashboard",
            symbol=None,
            payload={"actor": "owner_dashboard", "login": login_id, "server": server},
        )

    return {**preview_mt5_binding(client=client), "logged_in": True}


def confirm_mt5_binding(
    request: Mapping[str, Any], *, client=None,
    db_path: Path | None = None, binding_path: Path | None = None,
) -> dict:
    """Re-read MT5 and confirm the exact reviewed identity; V0 is one-time."""
    if (not isinstance(request, Mapping) or set(request) != {"expected_fingerprint", "confirmation"}
            or request.get("confirmation") != "BIND ACCOUNT"
            or not isinstance(request.get("expected_fingerprint"), str)
            or not HEX.fullmatch(request["expected_fingerprint"])):
        raise SetupDenied("MT5_BIND_CONFIRMATION_REQUIRED")
    from forex_ai.risk.account_guard import (
        DEFAULT_FINGERPRINT_PATH, AccountBindingError, bind_account, load_bound_fingerprint,
    )
    account = _probe_mt5(client)
    if not hmac.compare_digest(account["fingerprint"], request["expected_fingerprint"]):
        raise SetupDenied("MT5_ACCOUNT_CHANGED", 409)
    target_db = Path(db_path) if db_path is not None else load_runtime_config().db_path
    if not target_db.is_file():
        raise SetupDenied("SETUP_DB_UNAVAILABLE", 409)
    target_binding = Path(binding_path) if binding_path is not None else DEFAULT_FINGERPRINT_PATH
    if (not target_binding.parent.is_dir() or target_binding.parent.is_symlink()
            or target_binding.is_symlink()):
        raise SetupDenied("ACCOUNT_BINDING_PATH_UNSAFE", 409)
    with file_lock(target_binding.with_name(target_binding.name + ".setup.lock"),
                   exclusive=True, timeout_seconds=5):
        try:
            bound = load_bound_fingerprint(target_binding)
        except AccountBindingError as exc:
            raise SetupDenied("ACCOUNT_BINDING_INVALID", 409) from exc
        if bound and not hmac.compare_digest(bound, account["fingerprint"]):
            raise SetupDenied("ACCOUNT_REBIND_REQUIRES_SEPARATE_APPROVAL", 409)
        from forex_ai.journal.integration_repository import load_trading_control
        try:
            if load_trading_control(target_db).armed:
                raise SetupDenied("MT5_BIND_DISARM_REQUIRED", 409)
        except SetupDenied:
            raise
        except Exception as exc:
            raise SetupDenied("MT5_BIND_CONTROL_UNAVAILABLE", 409) from exc
        from forex_ai.journal.repository import insert_account
        from forex_ai.runtime.level_reset import recorded_baseline
        cleaned = {k: value for k, value in account.items() if k != "fingerprint"}
        insert_account(target_db, cleaned)
        fp = bind_account(cleaned, path=target_binding, audit_db_path=target_db)
        import sqlite3
        with sqlite3.connect(f"file:{target_db.resolve()}?mode=ro", uri=True) as con:
            v0 = recorded_baseline(con, login=int(cleaned["login"]),
                                   server=str(cleaned["server"]), currency=str(cleaned["currency"]),
                                   as_of=datetime.now(UTC))
        if v0 is None:
            raise SetupDenied("MT5_BASELINE_NOT_RECORDED", 503)
        algo_trading = _ensure_mt5_algo_trading(client) if client is not None else None
        if client is None:
            try:
                from forex_ai.mt5.client import MT5Client
                probe = MT5Client(load_runtime_config())
                if probe.connect():
                    try:
                        algo_trading = _ensure_mt5_algo_trading(probe)
                    finally:
                        probe.close()
            except Exception:
                pass
        return {
            "status": "BOUND_LEVEL0_ANCHORED", "fingerprint": fp,
            "v0": str(v0), "currency": cleaned["currency"],
            "armed": False, "trading_authorized": False,
            "algo_trading": algo_trading,
        }


_SWITCH_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$")
_SELF_HTTP_UNITS = frozenset({"forex-ai-dashboard.service", "forex-ai-owner-gateway.service"})
_RESTORE_FIRST_UNITS = ("forex-ai-observe.service",)


def _is_windows() -> bool:
    return os.name == "nt"


def _default_stop_writer_units() -> tuple[str, ...]:
    if _is_windows():
        return ()
    if shutil.which("systemctl") is None:
        raise RuntimeError("SYSTEMCTL_UNAVAILABLE")
    raw = subprocess.check_output(
        ["systemctl", "--user", "list-units", "forex-ai*", "--all", "--type=service,timer", "--output=json"],
        text=True,
        timeout=10,
    )
    units = json.loads(raw)
    restore = tuple(
        u["unit"] for u in units
        if u.get("unit") not in _SELF_HTTP_UNITS and u.get("active") in ("active", "reloading", "activating")
    )
    to_stop = [
        u["unit"] for u in units
        if u.get("unit") not in _SELF_HTTP_UNITS and u.get("active") not in ("inactive", "failed")
    ]
    if to_stop:
        try:
            subprocess.run(["systemctl", "--user", "stop", *to_stop], check=True, timeout=20)
            still_active: list[str] = []
            for unit in to_stop:
                state = subprocess.check_output(
                    ["systemctl", "--user", "show", unit, "-p", "ActiveState", "--value", "--no-pager"],
                    text=True,
                    timeout=5,
                ).strip()
                if state in ("active", "reloading", "activating"):
                    still_active.append(unit)
            if still_active:
                raise RuntimeError(f"SYSTEMD_WRITERS_STILL_ACTIVE:{','.join(still_active)}")
        except Exception as exc:
            try:
                failed = _default_restore_writer_units(restore)
            except (OSError, subprocess.SubprocessError):
                failed = list(restore)
            if failed:
                raise SetupDenied("SWITCH_STOP_WRITERS_FAILED", 503, details={
                    "restore_failed_units": failed,
                }) from exc
            raise
    return restore


def _default_restore_writer_units(units: tuple[str, ...]) -> list[str]:
    if not units or _is_windows():
        return []
    if shutil.which("systemctl") is None:
        return list(units)
    first = [u for u in _RESTORE_FIRST_UNITS if u in units]
    rest = [u for u in units if u not in _RESTORE_FIRST_UNITS]
    for group in (first, rest):
        if group:
            subprocess.run(["systemctl", "--user", "start", *group], check=False, timeout=20)
    failed: list[str] = []
    for unit in units:
        try:
            state = subprocess.check_output(
                ["systemctl", "--user", "show", unit, "-p", "ActiveState", "--value", "--no-pager"],
                text=True,
                timeout=5,
            ).strip()
        except Exception:
            state = "unknown"
        if state != "active":
            failed.append(unit)
    return failed


def _read_switch_requests(path: Path) -> dict[str, dict[str, Any]]:
    try:
        if path.is_symlink():
            raise ValueError("Switch receipt cannot be a symlink")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
            raise ValueError("Invalid switch receipt store")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SetupDenied("MT5_SWITCH_RECEIPTS_UNAVAILABLE", 503) from exc


def _write_switch_requests(path: Path, records: dict[str, dict[str, Any]]) -> None:
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=".switch-receipts-", delete=False) as handle:
            temp = Path(handle.name)
            json.dump(records, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError as exc:
        raise SetupDenied("MT5_SWITCH_RECEIPTS_UNAVAILABLE", 503) from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def switch_mt5_account_from_owner(
    request: Mapping[str, Any],
    *,
    client=None,
    db_path: Path | None = None,
    binding_path: Path | None = None,
    backup_dir: Path | None = None,
    config_dir: Path | None = None,
    stop_units: Callable[[], tuple[str, ...]] | None = None,
    restore_units: Callable[[tuple[str, ...]], list[str] | None] | None = None,
) -> dict:
    """Owner-only account switch: stop writers, re-verify flat, backup+verify DB, reset DB, rollback on error."""
    if (
        not isinstance(request, Mapping)
        or request.get("confirmation") != "SWITCH ACCOUNT"
        or not isinstance(request.get("expected_fingerprint"), str)
        or not HEX.fullmatch(request["expected_fingerprint"])
    ):
        raise SetupDenied("MT5_SWITCH_CONFIRMATION_REQUIRED")

    raw_req_id = request.get("request_id")
    req_id: str | None = None
    if raw_req_id is not None:
        if not isinstance(raw_req_id, str) or not _SWITCH_REQUEST_ID_RE.fullmatch(raw_req_id.strip()):
            raise SetupDenied("MT5_SWITCH_REQUEST_ID_INVALID")
        req_id = raw_req_id.strip()

    from forex_ai.journal.db import initialize, log_audit_event
    from forex_ai.journal.integration_repository import load_trading_control
    from forex_ai.journal.repository import insert_account
    from forex_ai.mt5.account_symbols import account_symbol_map_path, save_account_symbol_mapping
    from forex_ai.risk.account_guard import DEFAULT_FINGERPRINT_PATH, bind_account, load_bound_fingerprint
    from forex_ai.runtime.level_reset import recorded_baseline

    target_db = Path(db_path) if db_path is not None else load_runtime_config().db_path
    target_binding = Path(binding_path) if binding_path is not None else DEFAULT_FINGERPRINT_PATH
    if not target_binding.parent.is_dir() or target_binding.parent.is_symlink() or target_binding.is_symlink():
        raise SetupDenied("ACCOUNT_BINDING_PATH_UNSAFE", 409)

    sym_map_raw = request.get("symbol_mapping")
    validated_sym_map: dict[str, str] | None = None
    if sym_map_raw is not None:
        if not isinstance(sym_map_raw, Mapping):
            raise SetupDenied("MT5_SYMBOL_MAPPING_INVALID", 400)
        validated_sym_map = {}
        for k, v in sym_map_raw.items():
            ks = str(k).strip() if isinstance(k, str) else ""
            vs = str(v).strip() if isinstance(v, str) else ""
            if not ks or not vs or any(ch in ks + vs for ch in ("\r", "\n", "\x00")):
                raise SetupDenied("MT5_SYMBOL_MAPPING_INVALID", 400)
            validated_sym_map[ks] = vs

    stop_fn = stop_units if stop_units is not None else _default_stop_writer_units
    restore_fn = restore_units if restore_units is not None else _default_restore_writer_units
    idempotency_path = target_binding.with_name("account-switch-requests.json")
    switch_lock = target_binding.with_name(target_binding.name + ".setup.lock")
    expected_fingerprint = request["expected_fingerprint"]
    request_digest = hashlib.sha256(json.dumps(
        (expected_fingerprint, validated_sym_map or {}), sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()

    def prior_receipt() -> dict | None:
        if req_id is None:
            return None
        prior = _read_switch_requests(idempotency_path).get(req_id)
        if prior is None:
            return None
        stored_digest = prior.get("request_digest")
        if stored_digest is not None:
            if stored_digest != request_digest:
                raise SetupDenied("MT5_SWITCH_REQUEST_CONFLICT", 409)
            result = prior.get("result")
            if not isinstance(result, dict) or result.get("fingerprint") != expected_fingerprint:
                raise SetupDenied("MT5_SWITCH_OUTCOME_UNVERIFIED", 409)
            return result
        # Receipts written before request signatures can prove the account, not its mapping.
        if prior.get("fingerprint") != expected_fingerprint or validated_sym_map:
            raise SetupDenied("MT5_SWITCH_REQUEST_CONFLICT", 409)
        return prior

    if req_id is not None:
        with file_lock(switch_lock, exclusive=True, timeout_seconds=5):
            prior = prior_receipt()
            if prior is not None:
                return prior

    conn = client
    own_conn = False
    if conn is None:
        from forex_ai.mt5.client import MT5Client
        conn = MT5Client(load_runtime_config())
        if not conn.connect():
            raise SetupDenied("MT5_NOT_CONNECTED", 503)
        own_conn = True

    try:
        raw_acc = conn.account_info()
        if not raw_acc:
            raise SetupDenied("MT5_ACCOUNT_UNAVAILABLE", 503)
        account = _account_data(raw_acc)
        if not hmac.compare_digest(account["fingerprint"], request["expected_fingerprint"]):
            raise SetupDenied("MT5_ACCOUNT_CHANGED", 409)

        positions = conn.positions() if hasattr(conn, "positions") else []
        orders = conn.active_orders() if hasattr(conn, "active_orders") else []
        if not isinstance(positions, (list, tuple)) or not isinstance(orders, (list, tuple)):
            raise SetupDenied("MT5_EXPOSURE_VERIFICATION_FAILED", 409)
        if positions or orders:
            raise SetupDenied("SWITCH_REQUIRES_FLAT_ACCOUNT", 409)

        with file_lock(switch_lock, exclusive=True, timeout_seconds=5):
            prior = prior_receipt()
            if prior is not None:
                return prior

            if target_db.is_file():
                try:
                    if load_trading_control(target_db).armed:
                        raise SetupDenied("MT5_SWITCH_DISARM_REQUIRED", 409)
                except SetupDenied:
                    raise
                except Exception as exc:
                    raise SetupDenied("MT5_SWITCH_CONTROL_UNAVAILABLE", 409) from exc

            old_fp = load_bound_fingerprint(target_binding)
            if validated_sym_map:
                broker_names = _broker_symbol_names(conn)
                if broker_names is not None:
                    for broker_sym in validated_sym_map.values():
                        if broker_sym not in broker_names:
                            raise SetupDenied("MT5_SYMBOL_MAPPING_INVALID", 400)

            try:
                stopped_units = stop_fn()
            except SetupDenied:
                raise
            except Exception as exc:
                raise SetupDenied("SWITCH_STOP_WRITERS_FAILED", 503) from exc

            sym_map_path = account_symbol_map_path((Path(config_dir) / "account-symbol-map.json") if config_dir is not None else None)
            restore_failed: list[str] = []
            result: dict[str, Any] | None = None
            try:
                # Re-verify account & flat exposure AFTER stopping background writers.
                raw_acc2 = conn.account_info()
                if not raw_acc2:
                    raise SetupDenied("MT5_ACCOUNT_UNAVAILABLE", 503)
                account = _account_data(raw_acc2)
                if not hmac.compare_digest(account["fingerprint"], request["expected_fingerprint"]):
                    raise SetupDenied("MT5_ACCOUNT_CHANGED", 409)
                positions2 = conn.positions() if hasattr(conn, "positions") else []
                orders2 = conn.active_orders() if hasattr(conn, "active_orders") else []
                if not isinstance(positions2, (list, tuple)) or not isinstance(orders2, (list, tuple)):
                    raise SetupDenied("MT5_EXPOSURE_VERIFICATION_FAILED", 409)
                if positions2 or orders2:
                    raise SetupDenied("SWITCH_REQUIRES_FLAT_ACCOUNT", 409)
                if target_db.is_file():
                    from forex_ai.execution.manual_close_claim import owner_close_pending
                    from forex_ai.journal.db import session
                    with session(target_db) as con:
                        if owner_close_pending(con):
                            raise SetupDenied("CLOSE_ALL_RECONCILE_REQUIRED", 409)

                old_binding_bytes = target_binding.read_bytes() if target_binding.is_file() else None
                old_sym_map_bytes = sym_map_path.read_bytes() if sym_map_path.is_file() else None

                # 1. Backup existing journal and verify integrity before any destructive reset.
                backup_path: Path | None = None
                if target_db.is_file():
                    bdir = Path(backup_dir) if backup_dir is not None else target_db.parent / "switch-backups"
                    bdir.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                    backup_path = bdir / f"journal-pre-switch-{stamp}.sqlite"
                    import sqlite3
                    try:
                        with closing(sqlite3.connect(f"file:{target_db.resolve()}?mode=ro", uri=True, timeout=8)) as src:
                            with closing(sqlite3.connect(backup_path, timeout=8)) as dst:
                                src.backup(dst)
                        with closing(sqlite3.connect(f"file:{backup_path.resolve()}?mode=ro", uri=True, timeout=8)) as chk:
                            qc = chk.execute("PRAGMA quick_check").fetchone()
                            if not qc or qc[0] != "ok":
                                raise RuntimeError("BACKUP_QUICK_CHECK_FAILED")
                    except Exception as exc:
                        raise SetupDenied("SWITCH_BACKUP_FAILED", 500) from exc

                if req_id is not None:
                    records = _read_switch_requests(idempotency_path)
                    # An interrupted destructive switch is not safe to repeat blindly.
                    records[req_id] = {"request_digest": request_digest, "result": None}
                    _write_switch_requests(idempotency_path, records)

                try:
                    # Remove old DB and WAL/SHM/journal files only AFTER verified backup succeeds.
                    for suffix in ("", "-wal", "-shm", "-journal"):
                        p = Path(str(target_db) + suffix)
                        if p.exists():
                            p.unlink()

                    # 2. Initialize fresh journal (always DISARMED, never auto-ARM or alter execution switch).
                    initialize(target_db)
                    cleaned = {k: v for k, v in account.items() if k != "fingerprint"}
                    insert_account(target_db, cleaned)
                    fp = bind_account(cleaned, path=target_binding, confirm_overwrite=True, audit_db_path=target_db)

                    if validated_sym_map:
                        save_account_symbol_mapping(
                            cleaned,
                            validated_sym_map,
                            path=sym_map_path,
                        )

                    import sqlite3
                    with closing(sqlite3.connect(f"file:{target_db.resolve()}?mode=ro", uri=True)) as con:
                        v0 = recorded_baseline(
                            con,
                            login=int(cleaned["login"]),
                            server=str(cleaned["server"]),
                            currency=str(cleaned["currency"]),
                            as_of=datetime.now(UTC),
                        )
                    if v0 is None:
                        raise SetupDenied("MT5_BASELINE_NOT_RECORDED", 503)

                    log_audit_event(
                        target_db,
                        event_type="OPERATOR_SWITCH_ACCOUNT",
                        source="dashboard",
                        symbol=None,
                        payload={
                            "actor": "owner_dashboard",
                            "old_fingerprint": old_fp,
                            "new_fingerprint": fp,
                            "backup_path": str(backup_path) if backup_path else None,
                            "request_id": req_id,
                            "armed": False,
                        },
                    )
                    result = {
                        "status": "ACCOUNT_SWITCHED",
                        "old_fingerprint": old_fp,
                        "fingerprint": fp,
                        "v0": str(v0),
                        "currency": cleaned["currency"],
                        "backup_path": str(backup_path) if backup_path else None,
                        "armed": False,
                        "trading_authorized": False,
                    }
                except Exception:
                    # Rollback partial DB/binding/symbol-map state from verified backup.
                    for suffix in ("", "-wal", "-shm", "-journal"):
                        p = Path(str(target_db) + suffix)
                        if p.exists():
                            try:
                                p.unlink()
                            except OSError:
                                pass
                    if backup_path is not None and backup_path.is_file():
                        shutil.copy2(backup_path, target_db)
                    if old_binding_bytes is not None:
                        target_binding.write_bytes(old_binding_bytes)
                    elif target_binding.exists():
                        target_binding.unlink()
                    if old_sym_map_bytes is not None:
                        sym_map_path.write_bytes(old_sym_map_bytes)
                    elif sym_map_path.exists():
                        sym_map_path.unlink()
                    raise
            finally:
                try:
                    restore_out = restore_fn(stopped_units)
                    if isinstance(restore_out, (list, tuple)):
                        restore_failed = [str(u) for u in restore_out]
                except Exception:
                    restore_failed = list(stopped_units)

            assert result is not None
            result["algo_trading"] = _ensure_mt5_algo_trading(conn)
            if restore_failed:
                result["status"] = "ACCOUNT_SWITCHED_PARTIAL_RESTORE"
            result["restored_units"] = [u for u in stopped_units if u not in restore_failed]
            result["restore_failed_units"] = restore_failed
            if req_id is not None:
                records = _read_switch_requests(idempotency_path)
                records[req_id] = {"request_digest": request_digest, "result": result}
                _write_switch_requests(idempotency_path, records)
            return result
    finally:
        if own_conn:
            conn.close()


def send_owner_test_telegram(
    request: Mapping[str, Any] | None = None,
    *,
    config_dir: Path | None = None,
    post_fn=None,
) -> dict:
    """Send a test notification via Telegram Bot API using draft or saved config without saving."""
    from forex_ai.notifications.bot_api import send_bot_message

    req = request if isinstance(request, Mapping) else {}
    draft_chat = req.get("chat_id")
    draft_token = req.get("bot_token")
    if draft_token is not None and not isinstance(draft_token, str):
        raise SetupDenied("TELEGRAM_BOT_TOKEN_INVALID", 400)
    if draft_chat is not None and str(draft_chat).strip():
        cid_str = str(draft_chat).strip()
        if not RECIPIENT.fullmatch(cid_str) or int(cid_str) == 0:
            raise SetupDenied("TELEGRAM_BOT_CHAT_ID_INVALID", 400)

    msg = "FX-AI: Tin nhắn kiểm tra kênh thông báo riêng của Owner (Bot API)."
    kwargs: dict[str, Any] = {
        "config_dir": _root(config_dir),
        "chat_id": draft_chat,
        "bot_token_override": draft_token,
    }
    if post_fn is not None:
        kwargs["post_fn"] = post_fn
    res = send_bot_message(msg, **kwargs)
    return {
        "delivered": res.delivered,
        "status": res.status,
        "message_id": res.message_id,
        "error_code": res.error_code,
        "persisted": False,
    }


def save_owner_telegram_bot(
    request: Mapping[str, Any],
    *,
    config_dir: Path | None = None,
    db_path: Path | None = None,
) -> dict:
    """Persist Bot Token + Chat ID for the notification worker without sending a message."""
    if not isinstance(request, Mapping):
        raise SetupDenied("TELEGRAM_BOT_REQUEST_INVALID", 400)
    from forex_ai.journal.db import log_audit_event
    from forex_ai.notifications.bot_api import save_bot_settings

    raw_chat = request.get("chat_id")
    raw_token = request.get("bot_token")
    if raw_chat is None or (raw_token is not None and not isinstance(raw_token, str)):
        raise SetupDenied("TELEGRAM_BOT_REQUEST_INVALID", 400)
    try:
        saved = save_bot_settings(
            chat_id=raw_chat,
            bot_token=raw_token,
            config_dir=_root(config_dir),
        )
    except ValueError as exc:
        raise SetupDenied(str(exc), 400) from exc

    if db_path is not None and db_path.is_file():
        try:
            log_audit_event(
                db_path,
                event_type="OPERATOR_TELEGRAM_BOT_SAVED",
                source="dashboard",
                symbol=None,
                payload={"actor": "owner_dashboard", "chat_id": saved["chat_id"], "bot_token_set": saved["bot_token_set"]},
            )
        except Exception:
            pass
    return saved
