"""Lossless, bounded archival of old no-setup scans; never prune unarchived rows."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, ConfigDict, Field
from forex_ai.config import resolve_config_path
from forex_ai.journal.db import connect


class ArchiveSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: int = Field(default=1, ge=1, le=1)
    older_than_days: int = Field(ge=1)
    batch_size: int = Field(ge=1, le=10000)
    max_batches: int = Field(ge=1, le=100)
    min_free_bytes: int = Field(ge=0)


def load_archive_settings(path=None) -> ArchiveSettings:
    selected = resolve_config_path("scan-archive.json", path=path,
                                   env_var="FOREX_AI_SCAN_ARCHIVE_CONFIG")
    return ArchiveSettings.model_validate(json.loads(selected.read_text()))


def read_scan_archive(path: Path) -> dict:
    """Read/verify the retained artifact; its filename binds the complete contents."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != path.stem:
        raise ValueError("SCAN_ARCHIVE_CHECKSUM_MISMATCH")
    payload = json.loads(gzip.decompress(data))
    if payload.get("schema") != "forex-ai-scan-archive-v1":
        raise ValueError("SCAN_ARCHIVE_SCHEMA_INVALID")
    return payload


def archive_scan_records(db_path: Path, archive_dir: Path, *, settings: ArchiveSettings,
                         now: datetime | None = None) -> dict:
    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("archive time must be timezone-aware")
    cutoff = (now.astimezone(timezone.utc) - timedelta(days=settings.older_than_days)).isoformat()
    archive_dir.mkdir(parents=True, exist_ok=True)
    count, artifacts = 0, []
    for _ in range(settings.max_batches):
        con = connect(db_path)
        try:
            con.execute("BEGIN IMMEDIATE")
            rows = con.execute(
                "SELECT * FROM scan_records_v1 WHERE has_setup=0 AND observed_at_utc < ? "
                "ORDER BY observed_at_utc,scan_id LIMIT ?", (cutoff, settings.batch_size)
            ).fetchall()
            if not rows:
                con.rollback()
                break
            payload = {"schema": "forex-ai-scan-archive-v1", "table": "scan_records_v1",
                       "rows": [dict(row) for row in rows]}
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            packed = gzip.compress(raw, mtime=0)
            digest = hashlib.sha256(packed).hexdigest()
            target = archive_dir / (digest + ".gz")
            if shutil.disk_usage(archive_dir).free < settings.min_free_bytes + len(packed):
                raise OSError("SCAN_ARCHIVE_DISK_HEADROOM")
            if not target.exists():
                fd, name = tempfile.mkstemp(prefix=".scan-", dir=archive_dir)
                try:
                    with os.fdopen(fd, "wb") as out:
                        out.write(packed)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(name, target)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)
            # Verify the actual durable bytes before deleting anything from SQLite.
            if read_scan_archive(target) != payload:
                raise ValueError("SCAN_ARCHIVE_CONTENT_MISMATCH")
            o_dir = getattr(os, "O_DIRECTORY", None)
            if o_dir is not None:
                directory_fd = os.open(archive_dir, os.O_RDONLY | o_dir)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            con.executemany("DELETE FROM scan_records_v1 WHERE scan_id=? AND has_setup=0",
                            [(row["scan_id"],) for row in rows])
            con.commit()
            count += len(rows)
            artifacts.append({"path": str(target), "sha256": digest, "rows": len(rows)})
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()
    return {"status": "ARCHIVED" if count else "NO_ELIGIBLE_ROWS",
            "archived_rows": count, "artifacts": artifacts, "cutoff_utc": cutoff}
