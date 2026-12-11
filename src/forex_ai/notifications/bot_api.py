"""Telegram Bot API delivery for private Owner notifications (05 / TELEGRAM).

Updated: 2026-12-05 00:25
Independent from Telethon user-session transport and independent from the
04 / NEWS webhook ingest pipeline. Never logs or returns secret token values.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable


@dataclass(frozen=True)
class BotConfigStatus:
    bot_token_set: bool
    chat_id_set: bool
    ready: bool


@dataclass(frozen=True)
class BotDeliveryResult:
    delivered: bool
    status: str  # "DELIVERED" | "NOT_CONFIGURED" | "AUTH_FAILED" | "CHAT_UNAVAILABLE" | "TRANSPORT_ERROR"
    message_id: int | None = None
    error_code: str | None = None


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        return {}
    return out


def _resolve_bot_credentials(config_dir: Path | None = None) -> tuple[str, str]:
    root = Path(config_dir).expanduser() if config_dir is not None else Path(
        os.environ.get("FOREX_AI_CONFIG_DIR", str(Path.home() / ".config" / "forex-ai"))
    ).expanduser()
    env_data = _read_env_file(root / "telegram.env")
    # Never treat TELEGRAM_API_HASH as a Bot Token.
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or env_data.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (
        os.getenv("TELEGRAM_BOT_CHAT_ID")
        or env_data.get("TELEGRAM_BOT_CHAT_ID")
        or os.getenv("TELEGRAM_NOTIFY_USER_ID")
        or env_data.get("TELEGRAM_NOTIFY_USER_ID")
        or ""
    ).strip()
    return token, chat_id


def read_bot_status(config_dir: Path | None = None) -> BotConfigStatus:
    token, chat_id = _resolve_bot_credentials(config_dir)
    return BotConfigStatus(
        bot_token_set=bool(token),
        chat_id_set=bool(chat_id),
        ready=bool(token and chat_id),
    )


_CHAT_ID_RE = re.compile(r"^-?[0-9]{1,20}$")
SECRET_MASK = "••••••••••••••••"


def read_bot_settings(config_dir: Path | None = None) -> dict[str, Any]:
    """Read Bot API settings without ever returning the raw Bot Token."""
    token, chat_id = _resolve_bot_credentials(config_dir)
    return {
        "chat_id": chat_id,
        "bot_token_set": bool(token),
        "bot_token_display": SECRET_MASK if token else "",
        "ready": bool(token and chat_id),
        "worker_applied": False,
        "worker_applied_note": "Cấu hình đã lưu; worker chưa có xác nhận áp dụng từ tiến trình chạy.",
    }


def save_bot_settings(
    *,
    chat_id: str | int,
    bot_token: str | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """Persist Bot Token + Chat ID into telegram.env (0o600) without sending a message."""
    root = Path(config_dir).expanduser() if config_dir is not None else Path(
        os.environ.get("FOREX_AI_CONFIG_DIR", str(Path.home() / ".config" / "forex-ai"))
    ).expanduser()
    cid_str = str(chat_id).strip()
    if not _CHAT_ID_RE.fullmatch(cid_str) or int(cid_str) == 0:
        raise ValueError("TELEGRAM_BOT_CHAT_ID_INVALID")

    existing_token, _ = _resolve_bot_credentials(root)
    raw_tok = "" if bot_token is None else str(bot_token).strip()
    if any(ch in raw_tok for ch in ("\r", "\n", "\x00")):
        raise ValueError("TELEGRAM_BOT_TOKEN_INVALID")
    if raw_tok in ("", "***", SECRET_MASK):
        final_token = existing_token
    else:
        final_token = raw_tok

    env_path = root / "telegram.env"
    lines: list[str] = []
    if env_path.is_file() and not env_path.is_symlink():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    updates = {
        "TELEGRAM_BOT_CHAT_ID": cid_str,
        "TELEGRAM_BOT_TOKEN": final_token,
    }
    seen: set[str] = set()
    out_lines: list[str] = []
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#"):
            k = line.partition("=")[0].strip()
            if k in updates:
                seen.add(k)
                if updates[k]:
                    out_lines.append(f"{k}={updates[k]}")
                continue
        out_lines.append(line)
    for k, v in updates.items():
        if k not in seen and v:
            out_lines.append(f"{k}={v}")

    root.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=root, delete=False) as tmp:
        tmp.write("\n".join(out_lines) + ("\n" if out_lines else ""))
        tmp.flush()
        tmp_path = Path(tmp.name)
    try:
        tmp_path.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp_path, env_path)
    try:
        env_path.chmod(0o600)
    except OSError:
        pass

    return {
        "saved": True,
        "chat_id": cid_str,
        "bot_token_set": bool(final_token),
        "bot_token_display": SECRET_MASK if final_token else "",
        "ready": bool(final_token and cid_str),
        "worker_applied": False,
        "worker_applied_note": "Cấu hình đã lưu; worker chưa có xác nhận áp dụng từ tiến trình chạy.",
    }


def _default_post(url: str, payload: bytes, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


def send_bot_message(
    text: str,
    *,
    config_dir: Path | None = None,
    timeout: float = 10.0,
    post_fn: Callable[[str, bytes, float], tuple[int, bytes]] = _default_post,
    parse_mode: str | None = None,
    chat_id: str | int | None = None,
    bot_token_override: str | None = None,
) -> BotDeliveryResult:
    """Deliver a single message via Telegram Bot API without leaking token in errors."""
    resolved_token, resolved_chat_id = _resolve_bot_credentials(config_dir)
    raw_override = "" if bot_token_override is None else str(bot_token_override).strip()
    token = resolved_token if raw_override in ("", "***", SECRET_MASK) else raw_override
    if token in ("***", SECRET_MASK):
        token = ""
    target_chat = str(chat_id).strip() if chat_id is not None and str(chat_id).strip() else resolved_chat_id
    if not token:
        return BotDeliveryResult(delivered=False, status="NOT_CONFIGURED", error_code="TELEGRAM_BOT_TOKEN_MISSING")
    if not target_chat:
        return BotDeliveryResult(delivered=False, status="NOT_CONFIGURED", error_code="TELEGRAM_BOT_CHAT_ID_MISSING")

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload_dict: dict[str, Any] = {
        "chat_id": target_chat,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode and parse_mode.strip().lower() == "html":
        payload_dict["parse_mode"] = "HTML"
    body = json.dumps(payload_dict).encode("utf-8")
    try:
        status_code, raw = post_fn(url, body, timeout)
    except Exception as exc:
        # Sanitized: never include exception text that could contain the bot URL/token.
        return BotDeliveryResult(delivered=False, status="TRANSPORT_ERROR", error_code=type(exc).__name__)

    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        parsed = {}

    if status_code == 200 and parsed.get("ok") is True:
        msg = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
        mid = msg.get("message_id")
        return BotDeliveryResult(
            delivered=True,
            status="DELIVERED",
            message_id=int(mid) if isinstance(mid, int) else None,
        )
    if status_code in (401, 404):
        return BotDeliveryResult(delivered=False, status="AUTH_FAILED", error_code=f"BOT_HTTP_{status_code}")
    if status_code in (400, 403):
        return BotDeliveryResult(delivered=False, status="CHAT_UNAVAILABLE", error_code=f"BOT_HTTP_{status_code}")
    return BotDeliveryResult(delivered=False, status="TRANSPORT_ERROR", error_code=f"BOT_HTTP_{status_code}")


class BotApiNotifier:
    """Async-compatible NotificationWorker transport backed by Telegram Bot API."""

    def __init__(
        self,
        *,
        config_dir: Path | None = None,
        timeout: float = 10.0,
        post_fn: Callable[[str, bytes, float], tuple[int, bytes]] | None = None,
    ) -> None:
        self.config_dir = config_dir
        self.timeout = timeout
        self.post_fn = post_fn

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def send_message(
        self,
        text: str,
        parse_mode: str = "html",
        chat_id: str | int | None = None,
    ) -> bool:
        kwargs: dict[str, Any] = {
            "config_dir": self.config_dir,
            "timeout": self.timeout,
            "parse_mode": parse_mode,
            "chat_id": chat_id,
        }
        if self.post_fn is not None:
            kwargs["post_fn"] = self.post_fn
            result = send_bot_message(text, **kwargs)
        else:
            result = await asyncio.to_thread(send_bot_message, text, **kwargs)
        return result.delivered
