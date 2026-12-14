import pytest

from forex_ai import config


@pytest.fixture
def wheel(tmp_path, monkeypatch):
    monkeypatch.delenv('FOREX_AI_PROJECT_ROOT', raising=False)
    monkeypatch.setattr(config, '__file__', str(tmp_path / 'lib/site-packages/forex_ai/config.py'))
    for key in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(key, str(tmp_path / 'home'))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_override(wheel, monkeypatch):
    (wheel / 'pyproject.toml').touch()
    monkeypatch.setenv('FOREX_AI_PROJECT_ROOT', '~/release')
    assert config.resolve_project_root() == wheel / 'home/release'


def test_wheel_cwd(wheel):
    (wheel / 'deploy').mkdir()
    (wheel / 'deploy/strategy-package-pins.json').touch()
    assert config.resolve_project_root() == wheel


def test_wheel_current(wheel):
    current = wheel / 'home/apps/forex-ai/current'
    (current / 'config').mkdir(parents=True)
    (current / 'config/app.yaml').touch()
    assert config.resolve_project_root() == current


def test_no_markers_preserves_source_default(wheel):
    assert config.resolve_project_root() == wheel / 'lib'
