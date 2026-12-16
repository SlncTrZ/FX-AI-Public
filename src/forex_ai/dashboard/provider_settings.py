"""Owner-only Model & Fallback Provider configuration and functional testing (05 / SETTINGS).

Updated: 2026-12-05 13:05
Write-only secret handling: API keys are stored with 0o600 permissions, never
returned to the browser (masked as '***'), never written as literal '***', and
never sent to a changed endpoint. Functional tests probe only the selected
(role, slot) draft without falling back to other slots.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from forex_ai.dashboard.setup_v2 import SetupDenied, _root
from forex_ai.journal.db import log_audit_event

UTC = timezone.utc

PROVIDER_ROLES = ("decision", "reasoning", "vision")
PROVIDER_SLOTS = ("primary", "fallback1", "fallback2")
# Only these slots are synced into runtime env files consumed by FX-AI.
# Other saved slots remain saved/test-only and must be labelled as such.
RUNTIME_CONSUMERS: dict[tuple[str, str], str] = {
    ("decision", "primary"): "DECISION_MODEL_*",
    ("decision", "fallback1"): "DECISION_FALLBACK_MODEL_*",
    ("decision", "fallback2"): "DECISION_FALLBACK2_MODEL_*",
    ("vision", "primary"): "FOREX_AI_H1_VISION_*",
}
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")

# 1x1 transparent PNG (synthetic, no real account/trade data) for Vision probe.
_SYNTHETIC_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _atomic_write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd_path: Path | None = None
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        tmp.flush()
        fd_path = Path(tmp.name)
    try:
        fd_path.chmod(0o600)
    except OSError:
        pass
    os.replace(fd_path, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _read_env_map(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file() or path.is_symlink():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, _, v = s.partition("=")
            out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        return {}
    return out


def _update_env_file(path: Path, updates: Mapping[str, str]) -> None:
    existing_lines: list[str] = []
    if path.is_file() and not path.is_symlink():
        existing_lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in existing_lines:
        if "=" in line and not line.lstrip().startswith("#"):
            k = line.partition("=")[0].strip()
            if k in updates:
                seen.add(k)
                val = updates[k]
                if val:
                    new_lines.append(f"{k}={val}")
                continue
        new_lines.append(line)
    for k, val in updates.items():
        if k not in seen and val:
            new_lines.append(f"{k}={val}")
    _atomic_write_secret(path, "\n".join(new_lines) + ("\n" if new_lines else ""))


def _validate_endpoint(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise SetupDenied("PROVIDER_ENDPOINT_INVALID", 400)
    ep = raw.strip()
    if not ep:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in ep):
        raise SetupDenied("PROVIDER_ENDPOINT_INVALID", 400)
    parsed = urlsplit(ep)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise SetupDenied("PROVIDER_ENDPOINT_INVALID", 400)
    return ep


def _validate_model(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise SetupDenied("PROVIDER_MODEL_INVALID", 400)
    m = raw.strip()
    if not m:
        return ""
    if not _MODEL_RE.fullmatch(m):
        raise SetupDenied("PROVIDER_MODEL_INVALID", 400)
    return m


def _validate_api_key(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise SetupDenied("PROVIDER_API_KEY_INVALID", 400)
    k = raw.strip()
    if any(ch in k for ch in ("\r", "\n", "\x00")):
        raise SetupDenied("PROVIDER_API_KEY_INVALID", 400)
    return k


def _empty_store() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "saved_at_utc": None,
        "roles": {
            role: {
                slot: {"endpoint": "", "model": "", "api_key": ""}
                for slot in PROVIDER_SLOTS
            }
            for role in PROVIDER_ROLES
        },
    }


def _load_raw_store(base: Path) -> dict[str, Any]:
    store = _empty_store()
    json_path = base / "model-providers.json"
    if json_path.is_file() and not json_path.is_symlink():
        try:
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                store["saved_at_utc"] = loaded.get("saved_at_utc")
                roles = loaded.get("roles")
                if isinstance(roles, dict):
                    for role in PROVIDER_ROLES:
                        rnode = roles.get(role)
                        if not isinstance(rnode, dict):
                            continue
                        for slot in PROVIDER_SLOTS:
                            snode = rnode.get(slot)
                            if isinstance(snode, dict):
                                store["roles"][role][slot] = {
                                    "endpoint": str(snode.get("endpoint") or ""),
                                    "model": str(snode.get("model") or ""),
                                    "api_key": str(snode.get("api_key") or ""),
                                }
            return store
        except Exception:
            return store

    # Seed from existing env files if model-providers.json does not yet exist.
    d3_env = _read_env_map(base / "macro-pass1-d3.env")
    if d3_env:
        store["roles"]["decision"]["primary"] = {
            "endpoint": d3_env.get("DECISION_MODEL_URL", ""),
            "model": d3_env.get("DECISION_MODEL_NAME", ""),
            "api_key": d3_env.get("DECISION_MODEL_KEY") or d3_env.get("DECISION_MODEL_API_KEY") or "",
        }
        store["roles"]["decision"]["fallback1"] = {
            "endpoint": d3_env.get("DECISION_FALLBACK_MODEL_URL", ""),
            "model": d3_env.get("DECISION_FALLBACK_MODEL_NAME", ""),
            "api_key": d3_env.get("DECISION_FALLBACK_MODEL_KEY") or d3_env.get("DECISION_FALLBACK_API_KEY") or "",
        }
        store["roles"]["decision"]["fallback2"] = {
            "endpoint": d3_env.get("DECISION_FALLBACK2_MODEL_URL", ""),
            "model": d3_env.get("DECISION_FALLBACK2_MODEL_NAME", ""),
            "api_key": d3_env.get("DECISION_FALLBACK2_MODEL_KEY") or d3_env.get("DECISION_FALLBACK2_API_KEY") or "",
        }
    vis_env = _read_env_map(base / "h1-vision.env")
    if vis_env:
        store["roles"]["vision"]["primary"] = {
            "endpoint": vis_env.get("FOREX_AI_H1_VISION_ENDPOINT", ""),
            "model": vis_env.get("FOREX_AI_H1_VISION_MODEL", ""),
            "api_key": vis_env.get("FOREX_AI_H1_VISION_API_KEY", ""),
        }
    return store


def _public_projection(store: dict[str, Any]) -> dict[str, Any]:
    roles_out: dict[str, dict[str, Any]] = {}
    for role in PROVIDER_ROLES:
        roles_out[role] = {}
        for slot in PROVIDER_SLOTS:
            node = store["roles"][role][slot]
            has_key = bool(node.get("api_key"))
            consumer = RUNTIME_CONSUMERS.get((role, slot))
            roles_out[role][slot] = {
                "endpoint": node.get("endpoint", ""),
                "model": node.get("model", ""),
                "api_key_set": has_key,
                "api_key_display": "••••••••••••••••" if has_key else "",
                "runtime_scope": "RUNTIME_CONSUMED" if consumer else "SAVED_TEST_ONLY",
                "runtime_consumer": consumer,
            }
    return {
        "schema_version": 1,
        "saved_at_utc": store.get("saved_at_utc"),
        "worker_applied": False,
        "worker_applied_note": "Cấu hình đã lưu trên đĩa; worker chưa có xác nhận áp dụng từ tiến trình chạy.",
        "roles": roles_out,
    }


def read_provider_settings(*, config_dir: Path | None = None) -> dict[str, Any]:
    """Return masked provider settings without ever exposing stored API keys."""
    base = _root(config_dir)
    store = _load_raw_store(base)
    return _public_projection(store)


def _resolve_slot_key(
    *,
    submitted_endpoint: str,
    submitted_key: str,
    saved_slot: Mapping[str, Any],
) -> str:
    if not submitted_endpoint:
        return ""
    if submitted_key in ("", "***", "••••••••••••••••"):
        if submitted_endpoint == str(saved_slot.get("endpoint") or ""):
            return str(saved_slot.get("api_key") or "")
        # Endpoint changed without a new key: NEVER forward old key to new destination.
        return ""
    return submitted_key


def save_provider_settings(
    request: Mapping[str, Any],
    *,
    config_dir: Path | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Save Decision/Reasoning/Vision primary & fallback providers without mutating AI toggle or trading."""
    if not isinstance(request, Mapping) or not isinstance(request.get("roles"), Mapping):
        raise SetupDenied("PROVIDER_SETTINGS_INVALID", 400)

    base = _root(config_dir)
    current = _load_raw_store(base)
    updated = _empty_store()
    updated["saved_at_utc"] = datetime.now(UTC).isoformat()

    req_roles = request["roles"]
    for role in PROVIDER_ROLES:
        rnode = req_roles.get(role)
        if rnode is None:
            updated["roles"][role] = dict(current["roles"][role])
            continue
        if not isinstance(rnode, Mapping):
            raise SetupDenied("PROVIDER_SETTINGS_INVALID", 400)
        for slot in PROVIDER_SLOTS:
            snode = rnode.get(slot)
            if snode is None:
                updated["roles"][role][slot] = dict(current["roles"][role][slot])
                continue
            if not isinstance(snode, Mapping):
                raise SetupDenied("PROVIDER_SETTINGS_INVALID", 400)
            ep = _validate_endpoint(snode.get("endpoint"))
            model = _validate_model(snode.get("model"))
            raw_key = _validate_api_key(snode.get("api_key"))
            if (ep and not model) or (model and not ep):
                raise SetupDenied("PROVIDER_ENDPOINT_AND_MODEL_REQUIRED", 400)
            resolved_key = _resolve_slot_key(
                submitted_endpoint=ep,
                submitted_key=raw_key,
                saved_slot=current["roles"][role][slot],
            )
            updated["roles"][role][slot] = {
                "endpoint": ep,
                "model": model,
                "api_key": resolved_key,
            }

    _atomic_write_secret(base / "model-providers.json", json.dumps(updated, indent=2, sort_keys=True) + "\n")

    # Sync runtime env files for decision & vision without touching unrelated variables.
    dec = updated["roles"]["decision"]
    _update_env_file(
        base / "macro-pass1-d3.env",
        {
            "DECISION_MODEL_URL": dec["primary"]["endpoint"],
            "DECISION_MODEL_NAME": dec["primary"]["model"],
            "DECISION_MODEL_KEY": dec["primary"]["api_key"],
            "DECISION_FALLBACK_MODEL_URL": dec["fallback1"]["endpoint"],
            "DECISION_FALLBACK_MODEL_NAME": dec["fallback1"]["model"],
            "DECISION_FALLBACK_MODEL_KEY": dec["fallback1"]["api_key"],
            "DECISION_FALLBACK2_MODEL_URL": dec["fallback2"]["endpoint"],
            "DECISION_FALLBACK2_MODEL_NAME": dec["fallback2"]["model"],
            "DECISION_FALLBACK2_MODEL_KEY": dec["fallback2"]["api_key"],
        },
    )
    vis = updated["roles"]["vision"]["primary"]
    if vis["endpoint"] or (base / "h1-vision.env").is_file():
        _update_env_file(
            base / "h1-vision.env",
            {
                "FOREX_AI_H1_VISION_ENDPOINT": vis["endpoint"],
                "FOREX_AI_H1_VISION_MODEL": vis["model"],
                "FOREX_AI_H1_VISION_API_KEY": vis["api_key"],
            },
        )

    if db_path is not None and db_path.is_file():
        try:
            log_audit_event(
                db_path,
                event_type="OPERATOR_PROVIDER_SETTINGS_SAVED",
                source="dashboard",
                symbol=None,
                payload={
                    "actor": "owner_dashboard",
                    "roles": {
                        r: [s for s in PROVIDER_SLOTS if updated["roles"][r][s]["endpoint"]]
                        for r in PROVIDER_ROLES
                    },
                },
            )
        except Exception:
            pass

    out = _public_projection(updated)
    out["saved"] = True
    return out


def _default_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    with httpx.Client(
        timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
        follow_redirects=False,
        trust_env=False,
    ) as client:
        resp = client.post(url, content=body, headers=headers)
        return int(resp.status_code), resp.content


def _probe_target_and_body(role: str, endpoint: str, model: str) -> tuple[str, dict[str, Any]]:
    lower = endpoint.rstrip("/").lower()
    if lower.endswith("/api/generate"):
        if role == "vision":
            return endpoint, {
                "model": model,
                "prompt": "Describe the color of this 1x1 synthetic test image briefly.",
                "images": [_SYNTHETIC_PNG_B64],
                "stream": False,
            }
        prompt = (
            'Return ONLY valid JSON: {"decision":"ALLOW","reason":"healthcheck"}'
            if role == "decision"
            else "Reply with a short confirmation sentence."
        )
        return endpoint, {"model": model, "prompt": prompt, "stream": False}

    if lower.endswith("/decisions") or lower.endswith("/systemone"):
        return endpoint, {
            "model": model,
            "state": "Functional healthcheck probe only (no real trade data).",
            "questions": {
                "action": {
                    "type": "choice",
                    "instructions": "Synthetic healthcheck probe only. Choose execute if operational.",
                    "criteria": {
                        "execute": "Endpoint is operational",
                        "reject": "Endpoint is not operational",
                    },
                }
            },
        }

    target_url = endpoint if (lower.endswith("/chat/completions") or lower.endswith("/api/chat")) else f"{endpoint.rstrip('/')}/chat/completions"
    if role == "vision":
        content: Any = [
            {"type": "text", "text": "Confirm you can inspect this synthetic 1x1 test image. Reply with OK."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_SYNTHETIC_PNG_B64}"}},
        ]
    elif role == "decision":
        content = 'Functional probe only (no real trade data). Respond ONLY with JSON: {"decision":"ALLOW","confidence":1.0}'
    else:
        content = "Functional probe only. Reply with OK."

    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 256,
        "temperature": 0,
        "stream": False,
    }
    return target_url, body


def _extract_response_text(parsed: dict[str, Any]) -> str:
    choices = parsed.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        msg = first.get("message") if isinstance(first.get("message"), dict) else first.get("delta")
        if isinstance(msg, dict):
            if isinstance(msg.get("content"), str) and msg["content"].strip():
                return msg["content"]
            if isinstance(msg.get("reasoning_content"), str) and msg["reasoning_content"].strip():
                return msg["reasoning_content"]
    if isinstance(parsed.get("response"), str):
        return parsed["response"]
    msg_top = parsed.get("message")
    if isinstance(msg_top, dict) and isinstance(msg_top.get("content"), str):
        return msg_top["content"]
    return ""


def _parse_provider_response(raw_resp: bytes) -> tuple[dict[str, Any], str]:
    raw_text = raw_resp.decode("utf-8", errors="replace").strip() if raw_resp else ""
    if not raw_text:
        return {}, ""
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            return parsed, _extract_response_text(parsed).strip()
    except Exception:
        pass
    chunks: list[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if isinstance(obj, dict):
            piece = _extract_response_text(obj)
            if piece:
                chunks.append(piece)
    return {}, "".join(chunks).strip()


def test_provider_draft(
    request: Mapping[str, Any],
    *,
    config_dir: Path | None = None,
    timeout: float = 12.0,
    post_fn: Callable[[str, bytes, dict[str, str], float], tuple[int, bytes]] = _default_post,
) -> dict[str, Any]:
    """Test a single (role, slot) draft without saving, falling back, or changing AI/trading state."""
    if not isinstance(request, Mapping):
        raise SetupDenied("PROVIDER_TEST_INVALID", 400)
    role = str(request.get("role") or "").strip().lower()
    slot = str(request.get("slot") or "").strip().lower()
    if role not in PROVIDER_ROLES or slot not in PROVIDER_SLOTS:
        raise SetupDenied("PROVIDER_ROLE_OR_SLOT_INVALID", 400)

    ep = _validate_endpoint(request.get("endpoint"))
    model = _validate_model(request.get("model"))
    raw_key = _validate_api_key(request.get("api_key"))
    if not ep or not model:
        raise SetupDenied("PROVIDER_ENDPOINT_AND_MODEL_REQUIRED", 400)

    base = _root(config_dir)
    current = _load_raw_store(base)
    resolved_key = _resolve_slot_key(
        submitted_endpoint=ep,
        submitted_key=raw_key,
        saved_slot=current["roles"][role][slot],
    )

    target_url, body_dict = _probe_target_and_body(role, ep, model)
    headers = {"Content-Type": "application/json"}
    if resolved_key:
        headers["Authorization"] = f"Bearer {resolved_key}"

    try:
        status_code, raw_resp = post_fn(
            target_url,
            json.dumps(body_dict).encode("utf-8"),
            headers,
            timeout,
        )
    except Exception as exc:
        return {
            "ok": False,
            "role": role,
            "slot": slot,
            "endpoint": ep,
            "model": model,
            "status": "TRANSPORT_ERROR",
            "error_code": type(exc).__name__,
            "persisted": False,
        }

    if status_code != 200:
        err_status = "AUTH_FAILED" if status_code in (401, 403) else "PROVIDER_HTTP_ERROR"
        return {
            "ok": False,
            "role": role,
            "slot": slot,
            "endpoint": ep,
            "model": model,
            "status": err_status,
            "error_code": f"HTTP_{status_code}",
            "persisted": False,
        }

    parsed, text = _parse_provider_response(raw_resp)
    if role == "decision":
        valid_decision = (
            any(k in parsed for k in ("decision", "allowed", "action"))
            or any(isinstance(parsed.get(k), dict) and bool(parsed.get(k)) for k in ("answers", "results", "decisions", "questions", "data"))
        )
        if not valid_decision and text:
            try:
                inner = json.loads(text)
                if isinstance(inner, dict) and any(k in inner for k in ("decision", "allowed", "action")):
                    valid_decision = True
            except Exception:
                valid_decision = False
        if not valid_decision:
            return {
                "ok": False,
                "role": role,
                "slot": slot,
                "endpoint": ep,
                "model": model,
                "status": "INVALID_DECISION_FORMAT",
                "error_code": "PROVIDER_INVALID_DECISION_FORMAT",
                "persisted": False,
            }
    elif role == "reasoning":
        if not text:
            return {
                "ok": False,
                "role": role,
                "slot": slot,
                "endpoint": ep,
                "model": model,
                "status": "EMPTY_RESPONSE",
                "error_code": "PROVIDER_EMPTY_RESPONSE",
                "persisted": False,
            }
    elif role == "vision":
        if not text:
            return {
                "ok": False,
                "role": role,
                "slot": slot,
                "endpoint": ep,
                "model": model,
                "status": "VISION_UNSUPPORTED_OR_EMPTY",
                "error_code": "PROVIDER_VISION_UNSUPPORTED_OR_EMPTY",
                "persisted": False,
            }

    return {
        "ok": True,
        "role": role,
        "slot": slot,
        "endpoint": ep,
        "model": model,
        "status": "PASSED",
        "error_code": None,
        "persisted": False,
        "runtime_scope": "RUNTIME_CONSUMED" if (role, slot) in RUNTIME_CONSUMERS else "SAVED_TEST_ONLY",
    }
