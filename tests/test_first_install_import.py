import os
from pathlib import Path
import subprocess
import sys


def test_quick_install_imports_without_pythonpath(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/first_install.py'
    probe = '''
import runpy, sys
from pathlib import Path
install = runpy.run_path(sys.argv[1])['quick_install']
def stop(home):
    root = Path(sys.argv[1]).parents[1]
    assert Path(sys.modules['ci_release'].__file__) == root / 'scripts/ci_release.py'
    assert Path(sys.modules['forex_ai.versioning'].__file__) == root / 'src/forex_ai/versioning.py'
    raise SystemExit(0)
install.__globals__['_quick_install_lock'] = stop
install(archive=None, checksum=None, tag='', sha='', home=Path.cwd())
raise AssertionError('lock not reached')
'''
    subprocess.run([sys.executable, '-I', '-S', '-c', probe, str(script)], cwd=tmp_path,
                   env={**os.environ, 'PYTHONPATH': ''}, check=True, timeout=15)
