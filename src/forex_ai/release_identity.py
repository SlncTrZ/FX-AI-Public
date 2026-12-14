"""Immutable release identity and persistent entry fence shared by runtime processes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

RELEASE_HEADER = "X-Forex-AI-Release"
VERSIONED_ACTIONS = frozenset((
    "/api/control/arm",
    "/api/control/unkill",
    "/api/owner/close-all",
    "/api/strategy-mode",
    "/api/owner/instance-config",
    "/api/owner/execution-switch",
    "/api/owner/auto-update",
    "/api/owner/mt5-switch",
    "/api/owner/mt5-login",
    "/api/owner/mt5-algo-trading",
    "/api/owner/service-control",
    "/api/owner/service-active-all",
    "/api/owner/telegram-test",
    "/api/owner/telegram-bot",
    "/api/owner/providers",
    "/api/owner/providers/test",
))


def cutover_marker(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".local/state/forex-ai/release-maintenance"


def artifact_hash(root: Path, *, mutable_ui_config: bool = False) -> str:
    if not root.is_dir():
        raise FileNotFoundError(root)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts:
            continue
        if path.is_symlink():
            raise ValueError("RELEASE_ARTIFACT_SYMLINK")
        if not path.is_file() or (mutable_ui_config and relative.as_posix() == "assets/configUI.json"):
            continue
        digest.update(relative.as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def journal_fingerprint(path: Path) -> str:
    return hashlib.sha256(str(path.resolve()).encode()).hexdigest()


def bundle_fingerprint(payload: dict) -> str:
    body = {key: value for key, value in payload.items() if key != "bundle_fingerprint"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_running_bundle(root: Path, ui: Path) -> dict | None:
    path = root / "release_bundle.json"
    if not path.is_file():
        return None  # development or a pre-bundle release
    bundle = json.loads(path.read_text())
    stamp = json.loads((ui / "build-integrity.json").read_text())
    if (bundle.get("bundle_fingerprint") != bundle_fingerprint(bundle)
            or stamp.get("release_id") != bundle["release_id"]
            or artifact_hash(ui, mutable_ui_config=True) != bundle["frontend_sha256"]):
        raise RuntimeError("RELEASE_FRONTEND_INTEGRITY_FAILED")
    return bundle


def release_blocker(bundle: dict | None, route: str, supplied: str | None) -> tuple[int, str] | None:
    if route not in VERSIONED_ACTIONS:
        return None
    if cutover_marker().exists():
        return 503, "RELEASE_CUTOVER_IN_PROGRESS"
    if bundle is None or not bundle.get("release_id"):
        return 409, "RELEASE_BUNDLE_MISSING"
    if supplied != bundle["release_id"]:
        return 409, "RELEASE_MISMATCH_RELOAD_REQUIRED"
    return None
