"""Release integrity for the Telethon alert notifier.

Does not use Telegram credentials, connect to Telegram or start a daemon.
News ingest is webhook-based and must not import Telethon.
"""
from __future__ import annotations

from importlib import import_module, metadata
from pathlib import Path
import re
import tomllib

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
PINNED = {
    "telethon": "1.45.0",
    "pyaes": "1.6.1",
    "rsa": "4.9.1",
    "pyasn1": "0.6.5",
}


def test_telethon_is_part_of_the_standard_install_not_an_undeclared_runtime_addon():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    declared = {Requirement(value).name.lower(): Requirement(value)
                for value in project["project"]["dependencies"]}
    assert "telethon" in declared, "Telegram alert notifier is imported from the main application"
    assert str(declared["telethon"].specifier) == "==1.45.0"


def test_lock_is_hash_pinned_for_telethon_and_its_complete_runtime_dependency_chain():
    raw = (ROOT / "requirements.lock").read_text()
    lock = {}
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9_.-]+)==([0-9][A-Za-z0-9_.+-]*) --hash=sha256:([a-f0-9]{64})",
            line.strip(),
        )
        assert match is not None, "Each locked dependency requires an exact SHA-256 hash"
        name, version, digest = match.groups()
        key = name.lower().replace("_", "-")
        assert key not in lock, f"Duplicate locked package: {key}"
        lock[key] = (version, digest)
    for package, version in PINNED.items():
        assert package in lock, f"Dependency omitted from release lock: {package}"
        assert lock[package][0] == version


def test_telegram_notifier_imports_in_runtime_without_session_or_network_access():
    # Import-only smoke check. No TelegramClient instance or credential access.
    from telethon import TelegramClient, errors
    from forex_ai.notifications import TelethonNotifier
    module = import_module("forex_ai.notifications.telethon_client")
    assert TelegramClient and errors
    assert module.TelethonNotifier is TelethonNotifier
    notifier_script = (ROOT / "scripts/run_telegram_notifier.py").read_text()
    assert "from forex_ai.notifications.telethon_client import" in notifier_script


def test_installed_telegram_stack_matches_lock_for_release_checks():
    # Fail loudly in a newly built runtime missing these dependencies.
    for package, version in PINNED.items():
        assert metadata.version(package) == version, package


def test_news_ingest_path_has_no_telethon_dependency():
    for relative in ("src/forex_ai/macro/news_ingest.py", "src/forex_ai/macro/pass1.py"):
        source = (ROOT / relative).read_text()
        assert "telethon" not in source.lower()


def test_systemd_unit_launches_versioned_project_entrypoint():
    unit = (ROOT / "deploy/forex-ai-macro-pass1.service").read_text()
    launcher = ROOT / "scripts/run_macro_pass1.py"
    assert launcher.is_file()
    assert "scripts/run_macro_pass1.py" in unit
    assert "from forex_ai.macro.pass1 import run_cycle" in launcher.read_text()
