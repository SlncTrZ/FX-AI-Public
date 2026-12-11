"""Wheel seed contract; no application startup or external integrations."""
from pathlib import Path
import re
import tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
SEED_FILES = {
    "app.yaml", "llm.yaml", "market-context.yaml", "mt5_image.txt",
    "observation-worker.json", "risk.yaml", "runtime.env.template",
    "scalping-strategies.yaml", "scan-archive.json", "sizing-policy.json",
    "strategy-ranking.json", "strategy.yaml", "symbols.yaml",
}


def test_wheel_manifest_contains_complete_explicit_configuration_seeds():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    files = project["tool"]["setuptools"]["data-files"]
    assert set(files["share/forex-ai/config"]) == {
        "config/" + name for name in SEED_FILES
    }
    assert all((ROOT / path).is_file() for paths in files.values() for path in paths)


def test_distribution_rename_retains_the_legacy_import_and_data_namespace():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["project"]["name"] == "fx-ai"
    assert project["tool"]["setuptools"]["packages"]["find"]["where"] == ["src"]
    assert (ROOT / "src/forex_ai/__init__.py").is_file()
    assert not (ROOT / "src/fx_ai").exists()
    assert set(project["tool"]["setuptools"]["data-files"]) == {"share/forex-ai/config"}


def test_all_declared_runtime_requirements_have_compatible_hash_pins():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    locked = {}
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([\w.-]+)==([^ ]+) --hash=sha256:([a-f0-9]{64})", line)
        assert match, line
        name, version, _ = match.groups()
        name = canonicalize_name(name)
        assert name not in locked, name
        locked[name] = version
    for raw in project["project"]["dependencies"] + project["build-system"]["requires"]:
        requirement = Requirement(raw)
        name = canonicalize_name(requirement.name)
        assert name in locked, raw
        assert requirement.specifier.contains(locked[name]), raw
