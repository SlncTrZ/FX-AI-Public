"""Owner execution-switch control: explicit override with audit, never ARM."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Mapping

from forex_ai.config import execution_switch_path, execution_switch_status
from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.integration_repository import load_trading_control

CONFIRMATION = {True: "ENABLE-EXECUTION", False: "DISABLE-EXECUTION"}


def _atomic_write(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".exec-switch-",
                            delete=False) as tmp:
        temp = Path(tmp.name)
        os.chmod(temp, 0o600)
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def apply_execution_switch(request: Mapping[str, Any], *, db_path: Path | None = None,
                           config_dir: Path | None = None) -> dict:
    """Write the Owner override; enabling requires DISARMED and an exact phrase."""
    if not isinstance(request, Mapping) or set(request) != {"enabled", "confirmation"}:
        raise ControlDenied("EXECUTION_SWITCH_REQUEST_INVALID", 400)
    enabled = request["enabled"]
    if type(enabled) is not bool:
        raise ControlDenied("EXECUTION_SWITCH_REQUEST_INVALID", 400)
    if request["confirmation"] != CONFIRMATION[enabled]:
        raise ControlDenied("EXECUTION_SWITCH_CONFIRMATION_REQUIRED", 400)
    db = Path(db_path) if db_path is not None else None
    if db is None:
        from forex_ai.config import load_runtime_config
        db = load_runtime_config().db_path
    if not db.is_file():
        raise ControlDenied("CONTROL_DATABASE_MISSING", 503)
    state = load_trading_control(db)
    if enabled and state.armed:
        raise ControlDenied("EXECUTION_SWITCH_REQUIRES_DISARM", 409)
    path = execution_switch_path(config_dir)
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise ControlDenied("EXECUTION_SWITCH_CONFIG_ROOT_INVALID", 409)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ControlDenied("EXECUTION_SWITCH_PATH_INVALID", 409)
    before = execution_switch_status()
    previous = path.read_bytes() if path.is_file() and not path.is_symlink() else None
    payload = {
        "schema_version": 1,
        "enabled": enabled,
        "updated_at_utc": datetime.now(UTC).isoformat(),
        "actor": "owner_dashboard",
    }
    _atomic_write(path, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"))
    try:
        log_audit_event(db, event_type="OWNER_EXECUTION_SWITCH", source="owner_execution_switch",
                        payload={
                            "enabled": enabled,
                            "before_enabled": before["enabled"],
                            "before_source": before["source"],
                            "env_present": before["env_present"],
                            "config_enabled": before["config_enabled"],
                            "actor": "owner_dashboard",
                            "applies_at": "NEXT_WORKER_CHECK",
                            "armed_this_request": False,
                        })
    except Exception:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, previous)
        raise
    after = execution_switch_status()
    return {
        "status": "APPLIED",
        "override_recorded": True,
        "worker_observed": False,
        "enabled": after["enabled"],
        "source": after["source"],
        "env_present": after["env_present"],
        "applies_at": "NEXT_WORKER_CHECK",
        "warnings": after["warnings"],
        "armed_this_request": False,
    }
