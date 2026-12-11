import pytest
from pathlib import Path
import sys
import types

repo_root = Path(__file__).resolve().parents[1]
tests_dir = repo_root / "tests"
if str(tests_dir) not in sys.path:
    sys.path.insert(0, str(tests_dir))
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

if "tests" not in sys.modules:
    pkg = types.ModuleType("tests")
    pkg.__path__ = [str(tests_dir)]
    sys.modules["tests"] = pkg

from forex_ai.risk import account_guard


@pytest.fixture(autouse=True)
def isolate_account_fingerprint(tmp_path, monkeypatch):
    """Isolate on-disk account fingerprint during automated tests to avoid environment drift."""
    fake_path = tmp_path / "isolated_account_fingerprint"
    monkeypatch.setattr(account_guard, "DEFAULT_FINGERPRINT_PATH", fake_path)


@pytest.fixture(autouse=True)
def guard_bind_account_requires_explicit_path(monkeypatch):
    """W10: fail any test that calls bind_account via the module without a path.

    The real ``bind_account`` already raises on ``path=None``; this wrapper is
    defence-in-depth for callers that reach the function through the
    ``account_guard`` module attribute (e.g. debug-style scripts run under
    pytest). Test modules that did ``from forex_ai.risk.account_guard import
    bind_account`` hold the original function object, which enforces the same
    rule itself.
    """
    real_bind = account_guard.bind_account

    def guarded(account, *, path=None, **kwargs):
        if path is None:
            raise account_guard.AccountBindingError("ACCOUNT_BIND_PATH_REQUIRED")
        return real_bind(account, path=path, **kwargs)

    monkeypatch.setattr(account_guard, "bind_account", guarded)


@pytest.fixture(autouse=True)
def isolate_worker_runtime(tmp_path, monkeypatch):
    """Keep fixture worker locks/sockets separate from running production workers."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))


@pytest.fixture(autouse=True)
def isolate_repo_env(monkeypatch):
    """Strip host release/config overrides so tests run against this checkout."""
    monkeypatch.delenv("FOREX_AI_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("FOREX_AI_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES", raising=False)
    monkeypatch.delenv("FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES", raising=False)


@pytest.fixture(autouse=True)
def isolate_strategy_config(monkeypatch):
    """Ensure automated tests use the repository's bundled strategy config, not host user config."""
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("FOREX_AI_STRATEGY_CONFIG", str(repo_root / "config" / "strategy.yaml"))


@pytest.fixture(autouse=True)
def isolate_verified_execution_fixture(monkeypatch):
    """Install temporary test-only package entries lazily, restore after each test."""
    import execution_fixture
    import tests.execution_fixture as pkg_execution_fixture
    monkeypatch.setattr(execution_fixture, "_fixture_patch", monkeypatch)
    monkeypatch.setattr(pkg_execution_fixture, "_fixture_patch", monkeypatch)
    yield
    execution_fixture.cleanup_execution_fixture()
    pkg_execution_fixture.cleanup_execution_fixture()
