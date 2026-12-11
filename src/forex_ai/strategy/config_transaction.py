"""Crash barrier for a strategy YAML plus SQLite audit update.

Filesystem rename and SQLite commit are not one transaction. Persist a marker
before either changes; loaders fail closed until both complete. Recovery is an
explicit hash-guarded operation, never an automatic acceptance of a new mode.
Only hashes and revisions are stored in the marker, not configuration contents.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Iterator


def marker_path(active: Path) -> Path:
    return active.with_name(active.name + ".pending-audit.json")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sync_directory(directory: Path) -> None:
    flag=getattr(os,"O_DIRECTORY",None)
    if flag is not None:
        descriptor=os.open(directory,flag)
        try:os.fsync(descriptor)
        finally:os.close(descriptor)


def assert_transaction_complete(active: Path) -> None:
    if marker_path(active).exists():
        raise ValueError("STRATEGY_CONFIG_TRANSACTION_INCOMPLETE")


def _clear(marker: Path) -> None:
    marker.unlink()
    _sync_directory(marker.parent)


@contextmanager
def durable_config_update(active: Path, after: bytes, *, revision: str) -> Iterator[None]:
    """Caller holds the strategy control lock and handles ordinary rollback."""
    before=active.read_bytes()
    marker=marker_path(active)
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0)
    payload={"schema_version":1,"before_sha256":_sha(before),"after_sha256":_sha(after),
             "revision":revision}
    try:descriptor=os.open(marker,flags,0o600)
    except FileExistsError:
        raise ValueError("STRATEGY_CONFIG_TRANSACTION_INCOMPLETE") from None
    with os.fdopen(descriptor,"wb") as handle:
        handle.write((json.dumps(payload,sort_keys=True)+"\n").encode())
        handle.flush();os.fsync(handle.fileno())
    _sync_directory(marker.parent)
    try:
        yield
    except BaseException:
        # A successful caller rollback makes the predecessor safe to read again.
        # Otherwise preserve the barrier, including on partial rollback failure.
        if active.is_file() and _sha(active.read_bytes())==payload["before_sha256"]:
            _clear(marker)
        raise
    else:
        if _sha(active.read_bytes())!=payload["after_sha256"]:
            raise ValueError("STRATEGY_CONFIG_TRANSACTION_CONTENT_CHANGED")
        _clear(marker)


def recover_config_transaction(active: Path, db_path: Path, *, expected_sha256: str,
                               apply: bool = False) -> str:
    """Verify a restored predecessor or a committed successor before lifting the barrier."""
    from forex_ai.execution.locking import file_lock
    with file_lock(active.with_name(active.name+".control.lock"),exclusive=True,timeout_seconds=5):
        current=_sha(active.read_bytes())
        if current!=expected_sha256:
            raise ValueError("CONFIG_RECOVERY_REVISION_CONFLICT")
        marker=marker_path(active)
        if not marker.is_file() or marker.is_symlink():
            raise ValueError("CONFIG_RECOVERY_MARKER_UNAVAILABLE")
        data=json.loads(marker.read_text())
        if (not isinstance(data,dict) or data.get("schema_version")!=1
                or any(not isinstance(data.get(key),str) or len(data[key])!=64
                       or any(ch not in "0123456789abcdef" for ch in data[key])
                       for key in ("before_sha256","after_sha256","revision"))):
            raise ValueError("CONFIG_RECOVERY_MARKER_INVALID")
        if current==data.get("before_sha256"):
            outcome="RESTORED_PREDECESSOR_VERIFIED"
        elif current==data.get("after_sha256"):
            if not db_path.is_file():
                raise ValueError("CONFIG_RECOVERY_AUDIT_UNAVAILABLE")
            con=sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro",uri=True)
            try:
                rows=con.execute("SELECT payload_json FROM audit_events WHERE event_type IN "
                    "('OPERATOR_STRATEGY_MODE','OPERATOR_INSTANCE_CONFIG','OPERATOR_INSTANCE_CONFIG_ROLLBACK') "
                    "ORDER BY id DESC LIMIT 1024").fetchall()
            finally:con.close()
            confirmed=False
            for (raw,) in rows:
                record=json.loads(raw)
                if record.get("revision",record.get("restored_revision"))==data.get("revision"):
                    confirmed=True;break
            if not confirmed:
                raise ValueError("CONFIG_RECOVERY_COMMIT_UNPROVEN")
            outcome="COMMITTED_SUCCESSOR_VERIFIED"
        else:
            raise ValueError("CONFIG_RECOVERY_CONTENT_UNKNOWN")
        if apply:_clear(marker)
        return outcome
