"""Platform dependency-lock resolver tests (PLAT-H01).
Updated: 2026-11-12.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
LINUX_LOCK = (ROOT / "requirements.lock").read_text(encoding="utf-8")
WINDOWS_LOCK = (ROOT / "requirements-windows-sandbox.lock").read_text(encoding="utf-8")


class PlatformLockTests(unittest.TestCase):
    def setUp(self):
        script = ROOT / "scripts" / "first_install.py"
        self.assertTrue(script.is_file(), "missing installer script")
        spec = importlib.util.spec_from_file_location("product_installer_lock", script)
        assert spec is not None and spec.loader is not None
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

        self.venv = self.base / "venv"
        self.venv.mkdir()
        (self.venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
        self.python = self.venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.python.parent.mkdir(parents=True, exist_ok=True)
        self.python.write_bytes(b"fixture interpreter; never executed")

    def test_linux_resolves_linux_lock(self):
        # Explicit Linux parameters: the resolver must pick the Linux lock
        # on any host. The default (no-parameter) resolution is platform
        # dependent and is asserted separately below.
        lock_file, label = self.installer._platform_lock_file(
            ROOT, _os_name="posix", _sys_platform="linux", _machine="x86_64")
        self.assertEqual(lock_file, ROOT / "requirements.lock")
        self.assertIn("Linux x86_64", label)
        default_lock, _ = self.installer._platform_lock_file(ROOT)
        expected_default = ROOT / ("requirements-windows-sandbox.lock"
                                   if os.name == "nt" else "requirements.lock")
        self.assertEqual(default_lock, expected_default)

    def test_windows_resolves_windows_lock(self):
        # NOTE: os.name must not be patched: pathlib.Path dispatches on it
        # and instantiating a WindowsPath on Linux raises. The resolver
        # takes explicit platform parameters for exactly this reason.
        lock_file, label = self.installer._platform_lock_file(
            ROOT, _os_name="nt", _sys_platform="win32", _machine="AMD64")
        self.assertEqual(lock_file, ROOT / "requirements-windows-sandbox.lock")
        self.assertIn("Windows AMD64", label)

    def test_bad_platform_lock_header_rejected(self):
        # The bad header must be in the lock file this platform actually
        # resolves, carrying the OTHER platform's marker: on Windows the
        # resolver reads requirements-windows-sandbox.lock, on Linux
        # requirements.lock. Writing it to the wrong filename only proves
        # MISSING_REQUIREMENTS_LOCK, not the header check.
        src = self.base / "src"
        src.mkdir()
        if os.name == "nt":
            (src / "requirements-windows-sandbox.lock").write_text(LINUX_LOCK, encoding="utf-8")
        else:
            (src / "requirements.lock").write_text(WINDOWS_LOCK, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "LOCK_PLATFORM_MISMATCH"):
            self.installer._platform_lock_file(src)

    def test_unsupported_arch_rejected(self):
        with self.assertRaisesRegex(ValueError, "NO_APPROVED_LOCK_FOR_PLATFORM"):
            self.installer._platform_lock_file(
                ROOT, _os_name="nt", _sys_platform="win32", _machine="ARM64")

    def test_missing_lock_rejected(self):
        src = self.base / "empty"
        src.mkdir()
        with self.assertRaisesRegex(FileNotFoundError, "MISSING_REQUIREMENTS_LOCK"):
            self.installer._platform_lock_file(src)

    def test_provision_venv_uses_resolved_lock(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if "-c" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout='{"forex_ai": "0.0.1"}', stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with unittest.mock.patch.object(self.installer.subprocess, "run", fake_run):
            res = self.installer.provision_venv(source_root=ROOT, runtime_venv=self.venv)
        expected_lock = ROOT / ("requirements-windows-sandbox.lock"
                                if os.name == "nt" else "requirements.lock")
        self.assertEqual(res["status"], "VENV_READY")
        self.assertEqual(res["lock_file"], str(expected_lock))
        pip_calls = [c for c in calls if "-m" in c and "pip" in c]
        lock_calls = [c for c in pip_calls if "-r" in c]
        self.assertEqual(len(lock_calls), 1)
        self.assertEqual(lock_calls[0][lock_calls[0].index("-r") + 1], str(expected_lock))
        self.assertNotIn("--no-deps", lock_calls[0])


if __name__ == "__main__":
    unittest.main()
