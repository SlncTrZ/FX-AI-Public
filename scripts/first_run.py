#!/usr/bin/env python3
"""Core-first bootstrap and *read-only* legacy installation migration preflight.

Run from an unpacked, signed FX-AI release, not curl|sh. Account onboarding
and secrets are configured later through the authenticated Owner Console.
Migration never mutates, rebases equity, replaces symlinks or restarts services.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path

try:
    from scripts import first_install
except ModuleNotFoundError:  # Direct invocation from scripts/ directory.
    import first_install


def migration_preflight(
    *, home: Path, app_root: Path | None = None, runtime_venv: Path | None = None,
) -> dict:
    """Read-only inventory. An old install must be explicitly staged and migrated."""
    home = Path(home).expanduser().resolve()
    root = (Path(app_root) if app_root else home / "apps/forex-ai").expanduser()
    venv = (Path(runtime_venv) if runtime_venv else home / ".venvs/forex-ai-runtime").expanduser()
    aliases = {
        "core": root / "current",
        "owner": root.with_name("forex-ai-owner") / "current",
        "monitor": root.with_name("forex-ai-monitor") / "current",
        "venv": venv,
    }
    have_aliases = {key: path.is_symlink() and path.is_dir() for key, path in aliases.items()}
    config = home / ".config/forex-ai"
    data = home / ".local/share/forex-ai"
    legacy_db = root / "data/forex.db"
    external_db = data / "forex.db"
    legacy = root.exists() and not have_aliases["core"]
    identity: dict[str, str | None] = {"release_tag": None, "git_sha": None}
    installed_bundle = root / "release_bundle.json"
    if installed_bundle.is_file() and not installed_bundle.is_symlink():
        try:
            values = json.loads(installed_bundle.read_text(encoding="utf-8"))
            if isinstance(values, dict):
                for field in identity:
                    item = values.get(field)
                    if isinstance(item, str) and len(item) <= 128:
                        identity[field] = item
        except (ValueError, OSError, UnicodeError):
            pass
    journal_state = {"readable": False, "armed": None, "kill_switch": None,
                     "audited_baseline_present": None, "unresolved_order_intents": None}
    journal_path = external_db if external_db.is_file() else legacy_db
    if journal_path.is_file():
        try:
            with sqlite3.connect(journal_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as con:
                con.execute("PRAGMA query_only=ON")
                row = con.execute("SELECT armed,kill_switch FROM trading_control_state WHERE singleton=1").fetchone()
                count = con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='LEVEL_BASELINE_RESET'").fetchone()[0]
                unresolved = con.execute("SELECT COUNT(*) FROM order_intents_v1 WHERE state IN ('UNKNOWN','SEND_STARTED','PARTIALLY_FILLED')").fetchone()[0]
                journal_state = {"readable": True, "armed": bool(row[0]) if row else None,
                                 "kill_switch": bool(row[1]) if row else None,
                                 "audited_baseline_present": bool(count),
                                 "unresolved_order_intents": int(unresolved)}
        except (sqlite3.DatabaseError, OSError, ValueError):
            pass
    all_aliases = all(have_aliases.values())
    status = ("ATOMIC_LAYOUT_READY" if all_aliases else
              "LEGACY_LAYOUT_MIGRATION_REQUIRED" if legacy else "NOT_INSTALLED")
    return {
        "status": status,
        "read_only": True,
        "installed_release": identity,
        "alias_present": have_aliases,
        "config_present": config.is_dir(),
        "account_binding_present": (config / "account_fingerprint").is_file(),
        "database": {
            "external_present": external_db.is_file(),
            "legacy_present": legacy_db.is_file(),
            "journal": journal_state,
        },
        "next_gate": ("LIVE_RUNTIME_PRESERVED_CUTOVER_DEFERRED" if journal_state["armed"] is True
                      or (journal_state["unresolved_order_intents"] or 0) > 0 else
                      "UPDATE_POLICY_PREFLIGHT" if all_aliases else
                      "STOP_AND_STAGE_NON_DESTRUCTIVE_MIGRATION" if legacy else
                      "CORE_FIRST_INSTALL"),
        "migration_guards": [
            "Do not bootstrap over existing application directories",
            "Back up existing DB, config, account binding, V0/audit and service definitions",
            "Build a sealed release and new runtime venv as unpublished siblings",
            "Prove account identity, V0 and database migration compatibility read-only",
            "Do not stop any service; provision atomic aliases only in an Owner-approved maintenance window with verified rollback",
            "No ARM, broker send, silent account rebind or Level reset",
        ],
    }


def core_first_install(
    *, source_root: Path, app_root: Path, runtime_venv: Path,
    config_dir: Path | None = None, data_dir: Path | None = None,
    prebuilt_ui_dir: Path | None = None, services: bool = True,
) -> dict:
    """Reuse the approved installer; intentionally don't provision MT5 or Telethon."""
    source_root = Path(source_root).expanduser().resolve()
    app_root = Path(app_root).expanduser()
    runtime_venv = Path(runtime_venv).expanduser()
    cfg = Path(config_dir).expanduser() if config_dir else Path.home() / ".config/forex-ai"
    data = Path(data_dir).expanduser() if data_dir else Path.home() / ".local/share/forex-ai"
    if app_root.is_symlink() or (app_root.exists() and any(app_root.iterdir())):
        raise ValueError("CORE_INSTALL_EXISTING_STATE_USE_MIGRATION")
    if runtime_venv.exists() or runtime_venv.is_symlink():
        raise ValueError("CORE_INSTALL_EXISTING_VENV_USE_MIGRATION")
    if (runtime_venv.resolve().is_relative_to(app_root.resolve())
            or app_root.resolve().is_relative_to(runtime_venv.resolve())
            or source_root.is_relative_to(app_root.resolve())
            or app_root.resolve().is_relative_to(source_root)):
        raise ValueError("CORE_INSTALL_PATH_OVERLAP")
    # Core-first is a *fresh host* action, never an alternative DB migration.
    # Even with an empty new app root, existing operator config/journal binds
    # must not be reused or initialized by the fresh bootstrap.
    if ((cfg / "account_fingerprint").exists() or
            any((cfg / name).exists() for name in ("risk.yaml", "strategy.yaml", "execution.env")) or
            (data / "forex.db").exists()):
        raise ValueError("CORE_INSTALL_EXISTING_OPERATOR_STATE_USE_MIGRATION")
    ui_dir = Path(prebuilt_ui_dir) if prebuilt_ui_dir is not None else source_root / "dashboard/ui/dist"
    if not (ui_dir / "index.html").is_file():
        raise ValueError("CORE_UI_BUILD_REQUIRED")
    result = first_install.bootstrap(
        source_root=source_root, app_root=app_root, runtime_venv=runtime_venv,
        prebuilt_ui_dir=ui_dir, config_dir=cfg, data_dir=data,
        with_mt5=False, with_telethon=False, with_systemd=services,
    )
    installed = result.get("install", {}).get("status") == "INSTALLED"
    return {
        "status": "CORE_PROVISIONED" if installed else "CORE_INSTALL_INCOMPLETE",
        "broker": "NOT_CONFIGURED",
        "telethon": "NOT_CONFIGURED",
        "owner_console": "VERIFY_CREDENTIALS_AND_GATEWAY",
        "trading": "DISARMED_BY_DEFAULT",
        "installer_status": result["status"],
        "component_states": result.get("component_states", {}),
        "next_step": "Open authenticated Owner Console > CONFIG > FIRST RUN",
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["install", "plan-migration"])
    p.add_argument("--home", type=Path, default=Path.home())
    p.add_argument("--source-root", type=Path, default=Path.cwd())
    p.add_argument("--app-root", type=Path)
    p.add_argument("--runtime-venv", type=Path)
    p.add_argument("--config-dir", type=Path)
    p.add_argument("--data-dir", type=Path)
    p.add_argument("--prebuilt-ui-dir", type=Path)
    p.add_argument("--skip-services", action="store_true")
    args = p.parse_args()
    if args.action == "plan-migration":
        result = migration_preflight(home=args.home, app_root=args.app_root, runtime_venv=args.runtime_venv)
        print(json.dumps(result, sort_keys=True))
        return 0
    home = args.home.expanduser()
    app = args.app_root or home / "apps/forex-ai"
    venv = args.runtime_venv or home / ".venvs/forex-ai-core"
    try:
        result = core_first_install(
            source_root=args.source_root, app_root=app, runtime_venv=venv,
            config_dir=args.config_dir or home / ".config/forex-ai",
            data_dir=args.data_dir or home / ".local/share/forex-ai",
            prebuilt_ui_dir=args.prebuilt_ui_dir, services=not args.skip_services,
        )
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "INSTALL_BLOCKED", "reason": str(exc)}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "CORE_PROVISIONED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
