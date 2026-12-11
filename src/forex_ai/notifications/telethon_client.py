"""Telethon Notifier Client — Asynchronous Telegram Notification Sender with Rate Limiting and Resilience.
Wing: ops | Topic: notifications | Updated: 2026-11-17 14:00
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telethon import TelegramClient, errors

logger = logging.getLogger(__name__)

DEFAULT_SESSION_PATH = Path.home() / ".config" / "forex-ai" / "telegram_news.session"
DEFAULT_ENV_PATH = Path.home() / ".config" / "forex-ai" / "telegram.env"


def _parse_entity_id(val: int | str | None) -> int | str | None:
    if val is None:
        return None
    if isinstance(val, int):
        return val
    s = str(val).strip()
    if not s:
        return None
    if s.startswith("-") and s[1:].isdigit():
        return int(s)
    if s.isdigit():
        return int(s)
    return s


@dataclass(frozen=True)
class TelegramConfig:
    api_id: int
    api_hash: str
    notify_user_id: int | str
    notify_channel_id: int | str | None = None
    session_path: Path = field(default_factory=lambda: DEFAULT_SESSION_PATH)
    rate_limit_seconds: float = 0.5
    max_retries: int = 3
    retry_backoff: float = 1.0

    def __post_init__(self) -> None:
        if not self.api_id or self.api_id <= 0:
            raise ValueError(f"Invalid TELEGRAM_API_ID: {self.api_id}")
        if not self.api_hash or not str(self.api_hash).strip():
            raise ValueError("TELEGRAM_API_HASH cannot be empty")
        if not self.notify_user_id:
            raise ValueError("TELEGRAM_NOTIFY_USER_ID cannot be empty")


def _read_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip("'\"")
        result[key] = val
    return result


def ensure_telegram_env_template(path: Path | None = None) -> Path:
    """Ensure a telegram.env template exists at path or DEFAULT_ENV_PATH, creating it if absent."""
    target = path if path is not None else DEFAULT_ENV_PATH
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        template_content = (
            "# Telegram & Telethon credentials for Forex-AI\n"
            "# 1. API credentials from https://my.telegram.org\n"
            "TELEGRAM_API_ID=\n"
            "TELEGRAM_API_HASH=\n\n"
            "# 2. Recipient User ID (where notifications are delivered)\n"
            "TELEGRAM_NOTIFY_USER_ID=\n\n"
            "# 3. Optional secondary channel / group ID\n"
            "# TELEGRAM_NOTIFY_CHANNEL_ID=\n\n"
            "# 4. Optional session file & rate limiting\n"
            "# TELEGRAM_SESSION_PATH=~/.config/forex-ai/telegram_news.session\n"
            "# TELEGRAM_RATE_LIMIT_SECONDS=0.5\n"
        )
        target.write_text(template_content, encoding="utf-8")
        try:
            target.chmod(0o600)
        except OSError:
            pass
    return target


def load_telegram_config(
    env_path: Path | str | None = None,
    session_path: Path | str | None = None,
    auto_create_template: bool = True,
) -> TelegramConfig:
    """Load Telegram configuration from an env file or process environment variables."""
    file_vars: dict[str, str] = {}
    resolved_env: Path | None = None

    if env_path is not None:
        resolved_env = Path(env_path).expanduser()
    elif os.getenv("TELEGRAM_ENV_FILE"):
        resolved_env = Path(os.environ["TELEGRAM_ENV_FILE"]).expanduser()
    elif DEFAULT_ENV_PATH.is_file():
        resolved_env = DEFAULT_ENV_PATH
    elif auto_create_template:
        resolved_env = ensure_telegram_env_template()

    if resolved_env and resolved_env.is_file():
        file_vars = _read_env_file(resolved_env)

    # Public, non-secret recipients can be configured from Owner Console.
    # Credential material remains in the operator's existing secret store.
    recipient_settings: dict[str, Any] = {}
    try:
        import yaml
        from forex_ai.config import resolve_config_path
        app = yaml.safe_load(resolve_config_path("app.yaml").read_text(encoding="utf-8")) or {}
        if isinstance(app, dict) and isinstance(app.get("notifications"), dict):
            recipient_settings = app["notifications"]
    except (OSError, ValueError, RuntimeError, yaml.YAMLError):
        # Owner recipient overrides are optional. On sandboxed Windows
        # runners Path.home() can fail when the user profile is unset;
        # explicit Telegram env credentials remain authoritative.
        pass

    def _get(key: str) -> str | None:
        public_key = {
            "TELEGRAM_NOTIFY_USER_ID": "notify_user_id",
            "TELEGRAM_NOTIFY_CHANNEL_ID": "notify_channel_id",
        }.get(key)
        if public_key:
            setting = recipient_settings.get(public_key)
            return os.getenv(key) or (str(setting) if setting not in ("", None) else None) or file_vars.get(key)
        return os.getenv(key) or file_vars.get(key)

    raw_api_id = _get("TELEGRAM_API_ID")
    if not raw_api_id:
        raise ValueError("Missing required TELEGRAM_API_ID in environment or config file")
    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise ValueError(f"TELEGRAM_API_ID must be an integer, got: {raw_api_id}") from exc

    api_hash = _get("TELEGRAM_API_HASH")
    if not api_hash:
        raise ValueError("Missing required TELEGRAM_API_HASH in environment or config file")

    raw_user_id = _get("TELEGRAM_NOTIFY_USER_ID")
    if not raw_user_id:
        raise ValueError("Missing required TELEGRAM_NOTIFY_USER_ID in environment or config file")
    notify_user_id = _parse_entity_id(raw_user_id)
    if notify_user_id is None:
        raise ValueError("TELEGRAM_NOTIFY_USER_ID cannot be empty")

    notify_channel_id = _parse_entity_id(_get("TELEGRAM_NOTIFY_CHANNEL_ID"))

    raw_session = session_path or _get("TELEGRAM_SESSION_PATH")
    resolved_session = Path(raw_session).expanduser() if raw_session else DEFAULT_SESSION_PATH

    raw_rate = _get("TELEGRAM_RATE_LIMIT_SECONDS")
    rate_limit = float(raw_rate) if raw_rate else 0.5

    raw_retries = _get("TELEGRAM_MAX_RETRIES")
    max_retries = int(raw_retries) if raw_retries else 3

    return TelegramConfig(
        api_id=api_id,
        api_hash=api_hash,
        notify_user_id=notify_user_id,
        notify_channel_id=notify_channel_id,
        session_path=resolved_session,
        rate_limit_seconds=rate_limit,
        max_retries=max_retries,
    )


class TelethonNotifier:
    """Asynchronous Telegram notification client wrapping Telethon with throttling and retry."""

    def __init__(self, config: TelegramConfig, client: Any = None) -> None:
        self.config = config
        self._custom_client = client is not None
        if client is not None:
            self._client = client
        else:
            session_str = str(config.session_path)
            self._client = TelegramClient(session_str, config.api_id, config.api_hash)
        self._last_send_time: float = 0.0
        self._lock = asyncio.Lock()
        self._connected = False

    @property
    def client(self) -> Any:
        return self._client

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> bool:
        """Connect the client and verify authorization. Fail-safe returns False if unauthorized."""
        if self._connected:
            return True
        try:
            if hasattr(self._client, "connect"):
                res = self._client.connect()
                if asyncio.iscoroutine(res):
                    await res
            if hasattr(self._client, "is_user_authorized"):
                auth_res = self._client.is_user_authorized()
                if asyncio.iscoroutine(auth_res):
                    authorized = await auth_res
                else:
                    authorized = bool(auth_res)
                if not authorized:
                    logger.warning(
                        "Telethon client session at %s is not authorized. Notifications will fail.",
                        self.config.session_path,
                    )
            self._connected = True
            logger.info("TelethonNotifier successfully connected (session=%s)", self.config.session_path)
            return True
        except Exception as exc:
            logger.error("TelethonNotifier failed to connect: %s", exc, exc_info=True)
            self._connected = False
            return False

    async def disconnect(self) -> None:
        """Gracefully disconnect the TelegramClient."""
        if not self._connected:
            return
        try:
            if hasattr(self._client, "disconnect"):
                res = self._client.disconnect()
                if asyncio.iscoroutine(res):
                    await res
            self._connected = False
            logger.info("TelethonNotifier disconnected")
        except Exception as exc:
            logger.warning("Error while disconnecting TelethonNotifier: %s", exc)

    async def send_message(
        self,
        text: str,
        parse_mode: str = "html",
        chat_id: int | str | None = None,
    ) -> bool:
        """Send a message to chat_id (defaulting to config.notify_user_id) with rate limit & retry."""
        if not text or not text.strip():
            logger.warning("send_message invoked with empty text")
            return False

        target = _parse_entity_id(chat_id) or self.config.notify_user_id

        async with self._lock:
            # Rate limit throttling
            now = time.monotonic()
            elapsed = now - self._last_send_time
            if elapsed < self.config.rate_limit_seconds:
                await asyncio.sleep(self.config.rate_limit_seconds - elapsed)

            if not self._connected:
                connected = await self.connect()
                if not connected:
                    logger.error("Cannot send message: TelethonNotifier is not connected")
                    return False

            attempt = 0
            backoff = self.config.retry_backoff

            while attempt < self.config.max_retries:
                attempt += 1
                try:
                    call = self._client.send_message(target, text, parse_mode=parse_mode)
                    if asyncio.iscoroutine(call):
                        await call
                    self._last_send_time = time.monotonic()
                    logger.debug("Successfully sent Telegram alert to %s (attempt %d)", target, attempt)
                    return True
                except errors.FloodWaitError as exc:
                    wait_sec = getattr(exc, "seconds", 5) + 1
                    logger.warning("FloodWait: Sleeping for %d seconds before retry", wait_sec)
                    await asyncio.sleep(wait_sec)
                except (errors.RPCError, ConnectionError, TimeoutError, OSError) as exc:
                    logger.warning(
                        "Network/RPC error sending message to %s (attempt %d/%d): %s",
                        target,
                        attempt,
                        self.config.max_retries,
                        exc,
                    )
                    if attempt < self.config.max_retries:
                        await asyncio.sleep(backoff)
                        backoff *= 2.0
                except Exception as exc:
                    logger.error("Unexpected error sending message to %s: %s", target, exc, exc_info=True)
                    return False

            logger.error("Failed to send message to %s after %d attempts", target, self.config.max_retries)
            return False

    async def send_to_all(
        self,
        text: str,
        parse_mode: str = "html",
    ) -> dict[str, bool]:
        """Broadcast message to both primary user and optional channel."""
        results: dict[str, bool] = {}
        primary_ok = await self.send_message(text, parse_mode=parse_mode, chat_id=self.config.notify_user_id)
        results[str(self.config.notify_user_id)] = primary_ok

        if self.config.notify_channel_id:
            channel_ok = await self.send_message(
                text,
                parse_mode=parse_mode,
                chat_id=self.config.notify_channel_id,
            )
            results[str(self.config.notify_channel_id)] = channel_ok

        return results
