"""Exercise the release wheel command in a disposable source tree."""
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("polluted", [True, False])
def test_wheel_refuses_to_publish_orphan_python_modules(tmp_path, polluted):
    (tmp_path / "pyproject.toml").write_text(
        '[build-system]\nrequires=["setuptools==84.0.0", "wheel==0.48.0"]\n'
        'build-backend="setuptools.build_meta"\n'
        '[project]\nname="stale-wheel-probe"\nversion="0.0.1"\n'
        '[tool.setuptools.packages.find]\nwhere=["src"]\n', encoding="utf-8")
    package = tmp_path / "src" / "probe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    stale = tmp_path / "build" / "lib" / "probe" / "retired_kronos.py"
    if polluted:
        stale.parent.mkdir(parents=True)
        stale.write_text("RETIRED = True\n", encoding="utf-8")
    hook = ROOT / "setup.py"
    if hook.exists():
        shutil.copy2(hook, tmp_path / "setup.py")
    # Both platform locks install the exact build backend. Use it offline,
    # as in release.yml, rather than relying on a pre-populated uv cache.
    result = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-index", "--no-cache-dir",
         "--no-deps", "--no-build-isolation", "--wheel-dir", "dist", "."],
        cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    wheels = list((tmp_path / "dist").glob("*.whl"))
    if result.returncode:
        assert polluted
        assert "STALE_BUILD_MODULE" in result.stdout + result.stderr, result.stdout + result.stderr
        assert not wheels
    else:
        assert len(wheels) == 1
        with zipfile.ZipFile(wheels[0]) as wheel:
            assert "probe/retired_kronos.py" not in wheel.namelist()
