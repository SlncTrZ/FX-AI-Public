from __future__ import annotations

import hashlib
import math
import hmac
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from forex_ai.mt5.contracts import canonical_fingerprint

DEFAULT_FINGERPRINT_PATH = Path.home() / ".config" / "forex-ai" / "account_fingerprint"

# Versioned backups kept beside a binding file after a confirmed overwrite.
DEFAULT_BACKUP_KEEP = 5

_HEX_CHARS = frozenset("0123456789abcdef")


class AccountBindingError(RuntimeError):
    """Raised when persistent account identity cannot be trusted."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def account_fingerprint(account: Mapping[str, Any]) -> str:
    login = str(account.get("login") or "")
    server = str(account.get("server") or "")
    currency = str(account.get("currency") or "")
    if not login or not server or not currency:
        raise AccountBindingError("ACCOUNT_IDENTITY_UNAVAILABLE")
    payload = f"{server}|{login}|{currency}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def canonical_account_fingerprint(account: Mapping[str, Any]) -> str:
    login_raw = account.get("login")
    server = str(account.get("server") or "")
    currency = str(account.get("currency") or "")
    if isinstance(login_raw, bool) or not login_raw or not server or not currency:
        raise AccountBindingError("ACCOUNT_IDENTITY_UNAVAILABLE")
    try:
        login = int(login_raw)
    except (TypeError, ValueError) as exc:
        raise AccountBindingError("ACCOUNT_IDENTITY_UNAVAILABLE") from exc
    if not login:
        raise AccountBindingError("ACCOUNT_IDENTITY_UNAVAILABLE")
    return canonical_fingerprint({"login": login, "server": server, "currency": currency})


def _is_valid_fingerprint(value: str | None) -> bool:
    return (
        value is not None
        and len(value) == 64
        and all(ch in _HEX_CHARS for ch in value)
    )


def _backup_previous_binding(target_path: Path, *, keep: int) -> str | None:
    """Preserve the previous binding bytes beside the target before overwrite.

    Returns the backup file name, or None when there was nothing to back up.
    Keeps the ``keep`` newest ``<name>.bak-<UTC timestamp>`` files.
    """
    if not target_path.exists():
        return None
    previous = target_path.read_bytes()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = target_path.with_name(f"{target_path.name}.bak-{stamp}")
    suffix = 2
    while backup_path.exists():
        backup_path = target_path.with_name(f"{target_path.name}.bak-{stamp}-{suffix}")
        suffix += 1
    backup_path.write_bytes(previous)
    backup_path.chmod(0o600)
    if keep > 0:
        backups = sorted(target_path.parent.glob(f"{target_path.name}.bak-*"))
        for stale in backups[: max(0, len(backups) - keep)]:
            stale.unlink(missing_ok=True)
    return backup_path.name


def bind_account(
    account: Mapping[str, Any],
    *,
    path: Path | None = None,
    confirm_overwrite: bool = False,
    audit_db_path: Path | None = None,
    backup_keep: int = DEFAULT_BACKUP_KEEP,
) -> str:
    """Explicitly bind one broker account identity.

    Production runtime never calls this automatically. It is an owner-controlled
    provisioning operation so a process restart cannot silently trust whichever
    account MT5 happens to expose first.

    Hardening (W10, 2026-11-21 — prevents a repeat of the 2026-11-19 incident
    where a debug script called ``bind_account(...)`` with no ``path`` and
    silently overwrote the live binding):

    - ``path`` is mandatory. ``None`` raises
      ``AccountBindingError("ACCOUNT_BIND_PATH_REQUIRED")`` instead of falling
      back to the live default fingerprint file.
    - Overwriting an existing binding that holds a *different* fingerprint
      (or unparseable bytes) requires explicit ``confirm_overwrite=True``;
      otherwise ``AccountBindingError(
      "ACCOUNT_BINDING_OVERWRITE_REQUIRES_CONFIRMATION")`` is raised and the
      file is left untouched. Re-binding the *same* fingerprint is idempotent
      and needs no confirmation.
    - When an existing binding is overwritten, its previous bytes are
      preserved in a timestamped ``<name>.bak-<UTC timestamp>`` file beside
      the target; the newest ``backup_keep`` backups are retained.
    - When ``audit_db_path`` is given, a successful bind appends an
      ``ACCOUNT_BOUND`` event via the journal audit writer. Both production
      callers (dashboard setup, bind CLI) pass their journal DB; a bind with
      no journal DB records no audit event. If the audit write fails, the
      binding file already holds the new fingerprint and the failure is
      raised as ``ACCOUNT_BIND_AUDIT_FAILED``; re-binding the same
      fingerprint is idempotent and retries the audit.
    """
    if path is None:
        raise AccountBindingError("ACCOUNT_BIND_PATH_REQUIRED")
    fp = account_fingerprint(account)
    target_path = Path(path)
    previous_raw: str | None = None
    if target_path.exists():
        previous_raw = target_path.read_text(encoding="utf-8").strip().lower()
        if previous_raw != fp and not confirm_overwrite:
            raise AccountBindingError("ACCOUNT_BINDING_OVERWRITE_REQUIRES_CONFIRMATION")
    backup_name: str | None = None
    if previous_raw is not None and previous_raw != fp:
        backup_name = _backup_previous_binding(target_path, keep=backup_keep)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(fp + "\n", encoding="utf-8")
    target_path.chmod(0o600)
    if audit_db_path is not None:
        try:
            from forex_ai.journal.db import log_audit_event

            def bind_amount(key: str) -> float | None:
                try:
                    value = float(account.get(key))
                except (TypeError, ValueError, OverflowError):
                    return None
                return value if math.isfinite(value) else None

            log_audit_event(
                Path(audit_db_path),
                event_type="ACCOUNT_BOUND",
                source="account_guard.bind_account",
                payload={
                    "fingerprint": fp,
                    "previous_fingerprint": previous_raw if _is_valid_fingerprint(previous_raw) else None,
                    "previous_raw_present": previous_raw is not None,
                    "overwritten": previous_raw is not None and previous_raw != fp,
                    "backup": backup_name,
                    "path": str(target_path),
                    "login": str(account.get("login") or ""),
                    "server": str(account.get("server") or ""),
                    "currency": str(account.get("currency") or ""),
                    "balance": bind_amount("balance"),
                    "equity": bind_amount("equity"),
                },
                entity_id=fp,
            )
        except Exception as exc:
            raise AccountBindingError("ACCOUNT_BIND_AUDIT_FAILED") from exc
    return fp


def load_bound_fingerprint(path: Path | None = None) -> str | None:
    target_path = path if path is not None else DEFAULT_FINGERPRINT_PATH
    if not target_path.exists():
        return None
    value = target_path.read_text(encoding="utf-8").strip().lower()
    if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        raise AccountBindingError("ACCOUNT_BINDING_INVALID")
    return value


def account_matches(account: Mapping[str, Any], path: Path | None = None) -> bool:
    try:
        expected = load_bound_fingerprint(path)
        if expected is None:
            return False
        actual = account_fingerprint(account)
    except AccountBindingError:
        return False
    return hmac.compare_digest(expected, actual)


def assert_account_matches(
    account: Mapping[str, Any],
    *,
    path: Path | None = None,
    require_binding: bool = True,
) -> str | None:
    """Verify persistent owner-bound identity and return its fingerprint.

    Read-only OBSERVE callers may use ``require_binding=False`` so a not-yet-bound
    research installation remains observable. Once a binding exists, mismatch is
    always fatal. Execution-capable callers must keep ``require_binding=True``.
    """
    expected = load_bound_fingerprint(path)
    if expected is None:
        if require_binding:
            raise AccountBindingError("ACCOUNT_BINDING_MISSING")
        return None
    actual = account_fingerprint(account)
    if not hmac.compare_digest(expected, actual):
        raise AccountBindingError("ACCOUNT_IDENTITY_MISMATCH")
    return expected
