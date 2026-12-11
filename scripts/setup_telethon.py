#!/usr/bin/env python3
"""Interactive Telegram authentication and channel discovery for Forex-AI.
Wing: code | Topic: telethon_setup | Updated: 2026-11-01 10:00
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from getpass import getpass
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.types import Channel, Chat


def _load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    res = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        res[k.strip()] = v.strip().strip("'\"")
    return res


def get_config_dir() -> Path:
    base = Path(os.environ.get("FOREX_AI_CONFIG_DIR", Path.home() / ".config" / "forex-ai"))
    base.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        base.chmod(0o700)
    return base


async def check_session_async() -> tuple[int, dict[str, object]]:
    """Non-interactive check of Telethon credentials and authorization status."""
    config_dir = get_config_dir()
    env_file = config_dir / "telegram.env"
    env_vars = _load_env_file(env_file)
    api_id_str = os.environ.get("TELEGRAM_API_ID") or env_vars.get("TELEGRAM_API_ID")
    api_hash = os.environ.get("TELEGRAM_API_HASH") or env_vars.get("TELEGRAM_API_HASH")
    session_path = config_dir / "telegram_news"
    session_file = Path(f"{session_path}.session")

    if not api_id_str or not api_hash:
        return 2, {
            "status": "TELETHON_CREDENTIALS_MISSING",
            "authorized": False,
            "env_file": str(env_file),
            "session_file": str(session_file),
        }
    try:
        api_id = int(api_id_str)
    except ValueError:
        return 2, {
            "status": "TELETHON_INVALID_API_ID",
            "authorized": False,
            "env_file": str(env_file),
            "session_file": str(session_file),
        }

    if not session_file.is_file():
        return 3, {
            "status": "TELETHON_SESSION_MISSING",
            "authorized": False,
            "env_file": str(env_file),
            "session_file": str(session_file),
        }

    client = TelegramClient(str(session_path), api_id, api_hash)
    try:
        await client.connect()
        authorized = bool(await client.is_user_authorized())
        if not authorized:
            return 3, {
                "status": "TELETHON_SESSION_UNAUTHORIZED",
                "authorized": False,
                "env_file": str(env_file),
                "session_file": str(session_file),
            }
        me = await client.get_me()
        return 0, {
            "status": "TELETHON_AUTHORIZED",
            "authorized": True,
            "env_file": str(env_file),
            "session_file": str(session_file),
            "username": getattr(me, "username", None),
        }
    finally:
        await client.disconnect()


def normalize_phone(number: str) -> str:
    """Local-only phone normalization, never echo caller's input."""
    raw = number.strip().replace(" ", "")
    if not re.fullmatch(r"\+?[0-9]{9,16}", raw):
        raise ValueError("TELETHON_PHONE_INVALID")
    if raw.startswith("0") and len(raw) in (10, 11):
        return "+84" + raw[1:]
    return raw if raw.startswith("+") else "+" + raw


async def main_async(*, non_interactive: bool = False) -> int:
    config_dir = get_config_dir()
    env_vars = _load_env_file(config_dir / "telegram.env")

    api_id_str = os.environ.get("TELEGRAM_API_ID") or env_vars.get("TELEGRAM_API_ID")
    api_hash = os.environ.get("TELEGRAM_API_HASH") or env_vars.get("TELEGRAM_API_HASH")

    if not api_id_str or not api_hash:
        print("LỖI: Chưa cấu hình TELEGRAM_API_ID hoặc TELEGRAM_API_HASH trong ~/.config/forex-ai/telegram.env")
        return 1

    try:
        api_id = int(api_id_str)
    except ValueError:
        print("LỖI: TELEGRAM_API_ID phải là số nguyên")
        return 1

    session_path = config_dir / "telegram_news"
    print("========================================================================")
    print("   FOREX-AI — TELETHON AUTHENTICATION & CHANNEL SCANNER")
    print("========================================================================")
    print(f"[*] Session file: {session_path}.session")
    print(f"[*] API ID: {api_id}")
    print("[*] Đang kết nối tới máy chủ Telegram...")

    client = TelegramClient(str(session_path), api_id, api_hash)
    await client.connect()

    if not await client.is_user_authorized():
        if non_interactive or not sys.stdin.isatty():
            await client.disconnect()
            print("[!] TELETHON_SESSION_LOGIN_REQUIRED: Cần chạy tương tác để nhập mã OTP Telegram.")
            return 3
        print("\n[!] Tài khoản chưa được đăng nhập. Bắt đầu xác thực Telegram:")
        print("    (Mã OTP sẽ được gửi về ứng dụng Telegram trên điện thoại/máy tính của Anh)\n")

        def _get_phone() -> str:
            return normalize_phone(getpass("Số điện thoại Telegram (ẩn nhập liệu): "))

        await client.start(
            phone=_get_phone,
            code_callback=lambda: getpass("Mã Telegram OTP (ẩn nhập liệu): "),
            password=lambda: getpass("Mật khẩu Telegram 2FA nếu có (ẩn nhập liệu): "),
        )
    else:
        print("[+] Phiên đăng nhập đã tồn tại và hợp lệ!")

    me = await client.get_me()
    me_id = getattr(me, "id", "N/A")
    print("[+] Phiên Telegram đã được xác thực thành công.")
    print(f"[+] Recipient User ID: {me_id}\n")

    print("========================================================================")
    print("   DANH SÁCH CÁC CHANNELS & NHÓM TIN TỨC TRÊN TÀI KHOẢN")
    print("========================================================================")
    print(f"{'STT':<4} | {'ID':<15} | {'LOẠI':<10} | {'USERNAME':<20} | {'TÊN CHANNEL / NHÓM'}")
    print("-" * 80)

    channels = []
    idx = 1
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if isinstance(entity, (Channel, Chat)):
            is_broadcast = getattr(entity, "broadcast", False)
            ctype = "Channel" if is_broadcast else "Supergroup"
            uname = f"@{entity.username}" if getattr(entity, "username", None) else "Private"
            title = dialog.title
            print(f"{idx:<4} | {dialog.id:<15} | {ctype:<10} | {uname:<20} | {title}")
            channels.append({
                "index": idx,
                "id": dialog.id,
                "title": title,
                "type": ctype,
                "username": uname,
                "entity": entity,
            })
            idx += 1

    if not channels:
        print("[-] Không tìm thấy Channel hoặc Supergroup nào trên tài khoản này.")
    else:
        print("-" * 80)
        print(f"[+] Tìm thấy tổng cộng {len(channels)} channels/nhóm.")

    await client.disconnect()

    # The session contains authentication material. It must never be
    # silently copied off-host based on an environment variable.
    # Future transfers require an explicit, reviewed Owner operation.
    session_file = config_dir / "telegram_news.session"
    if session_file.is_file() and os.name != "nt":
        session_file.chmod(0o600)
    print("\n[+] Local Telethon setup complete. Session was not transferred.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Non-interactive session/credentials verification")
    parser.add_argument("--non-interactive", action="store_true", help="Never prompt for OTP on stdin")
    args = parser.parse_args()
    if args.check:
        code, payload = asyncio.run(check_session_async())
        print(json.dumps(payload))
        return code
    return asyncio.run(main_async(non_interactive=args.non_interactive))


if __name__ == "__main__":
    raise SystemExit(main())
