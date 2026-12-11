"""No Telethon secrets/OTP enter Owner HTTP or implicit remote copy."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import setup_telethon as onboarding


@pytest.mark.parametrize(("raw", "normalized"), [
    ("0123456789", "+84123456789"), ("+84123456789", "+84123456789"),
    ("84123456789", "+84123456789"),
])
def test_phone_normalization_is_pure_and_has_no_print(raw, normalized, capsys):
    assert onboarding.normalize_phone(raw) == normalized
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("raw", ["", "nonsense", "+84;command", "+12\n44", "-12345"])
def test_invalid_phone_is_rejected(raw):
    with pytest.raises(ValueError, match="TELETHON_PHONE_INVALID"):
        onboarding.normalize_phone(raw)


class FakeTelegramClient:
    instances = []
    def __init__(self, session, api_id, api_hash):
        self.session = session
        self.api_id = api_id
        self.received = None
        self.started = False
        self.disconnected = False
        self.__class__.instances.append(self)
    async def connect(self): return None
    async def is_user_authorized(self): return False
    async def start(self, *, phone, code_callback, password):
        self.started = True
        self.received = (phone(), code_callback(), password())
        Path(self.session + ".session").write_bytes(b"synthetic-placeholder")
    async def get_me(self): return SimpleNamespace(id=1234567, username="demo", phone="123456")
    async def iter_dialogs(self):
        if False:
            yield None
    async def disconnect(self): self.disconnected = True


def test_operator_only_interactive_otp_is_hidden_and_never_auto_transferred(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "synthetic-example")
    # Deliberately hostile transport value must be inert: NO implicit SCP or shell.
    monkeypatch.setenv("FOREX_AI_GATEWAY_SSH_HOST", "test;untrusted-command")
    monkeypatch.setattr(onboarding, "TelegramClient", FakeTelegramClient)
    monkeypatch.setattr(onboarding.sys.stdin, "isatty", lambda: True)
    entered = iter(("0123456789", "123456", "synthetic-2fa"))
    monkeypatch.setattr(onboarding, "getpass", lambda prompt: next(entered))
    FakeTelegramClient.instances.clear()

    assert asyncio.run(onboarding.main_async()) == 0
    created = FakeTelegramClient.instances[-1]
    assert created.started and created.disconnected
    assert created.received == ("+84123456789", "123456", "synthetic-2fa")
    output = capsys.readouterr().out
    assert "0123456789" not in output
    assert "+84123456789" not in output
    assert "synthetic-2fa" not in output
    assert "test;untrusted-command" not in output
    session = tmp_path / "telegram_news.session"
    assert session.is_file()
    if os.name != "nt":
        assert session.stat().st_mode & 0o077 == 0
        assert tmp_path.stat().st_mode & 0o077 == 0


def test_noninteractive_unauthorized_session_does_not_prompt_or_write(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "synthetic-example")
    monkeypatch.setattr(onboarding, "TelegramClient", FakeTelegramClient)
    def prompt(_):
        raise AssertionError("interactive prompt must not run in CI")
    monkeypatch.setattr(onboarding, "getpass", prompt)
    FakeTelegramClient.instances.clear()
    assert asyncio.run(onboarding.main_async(non_interactive=True)) == 3
    assert not FakeTelegramClient.instances[-1].started
    assert FakeTelegramClient.instances[-1].disconnected
    assert not (tmp_path/"telegram_news.session").exists()


def test_telethon_source_contains_no_remote_shell_copy():
    source = Path(onboarding.__file__).read_text(encoding="utf-8")
    assert "shell=True" not in source
    assert "scp " not in source
    assert "subprocess.run" not in source
