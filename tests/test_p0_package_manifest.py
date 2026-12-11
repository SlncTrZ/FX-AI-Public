import hashlib
import tempfile
import unittest
from pathlib import Path

import yaml

from forex_ai.strategy.package_manifest import PackageManifestError, inspect_package


class PackageManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pkg = self.root / "XAUUSD" / "M15_Example"
        self.pkg.mkdir(parents=True)
        self.contents = {
            "strategy.py": b'raise RuntimeError("must never import")\n',
            "parameters.py": b'# schema fixture\n',
            "config.yaml": b'parameters:\n  decision_timeframe: M15\n',
            "tests/test_strategy.py": b'# test fixture\n',
            "evidence/README.md": b'Unverified research fixture.\n',
        }
        for name, data in self.contents.items():
            path = self.pkg / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
        self.manifest = {
            "schema_version": 1, "strategy_id": "example_strategy",
            "version": "1.0.0", "instrument": "XAUUSD",
            "decision_timeframe": "M15", "signal_clock": "closed_bar",
            "files": {},
        }
        self.write_manifest()

    def write_manifest(self):
        self.manifest["files"] = {
            name: hashlib.sha256(data).hexdigest()
            for name, data in self.contents.items()
        }
        (self.pkg / "manifest.yaml").write_text(
            yaml.safe_dump(self.manifest), encoding="utf-8")

    def reject(self, code, **kwargs):
        with self.assertRaisesRegex(PackageManifestError, code):
            inspect_package(self.root, self.pkg, **kwargs)

    def test_valid_is_inert_and_unapproved(self):
        result = inspect_package(self.root, self.pkg)
        self.assertFalse(result.approved)
        self.assertEqual(result.instrument, "XAUUSD")
        self.assertTrue(inspect_package(
            self.root, self.pkg, approved_fingerprints={result.fingerprint}).approved)

    def test_folder_mismatch(self):
        self.manifest["instrument"] = "EURUSD"
        self.write_manifest()
        self.reject("FOLDER_SCOPE_MISMATCH")

    def test_tampered_source(self):
        (self.pkg / "strategy.py").write_bytes(b"changed")
        self.reject("FILE_HASH_MISMATCH")

    def test_unlisted_file(self):
        (self.pkg / "unexpected.py").write_bytes(b"changed")
        self.reject("PACKAGE_INVENTORY_MISMATCH")

    def test_bytecode_cache_is_not_package_payload(self):
        """In-place test runs must not break the pinned inventory."""
        baseline = inspect_package(self.root, self.pkg).fingerprint
        for cache in (self.pkg / "tests" / "__pycache__", self.pkg / "__pycache__"):
            cache.mkdir()
            (cache / "artifact.cpython-312-pytest.pyc").write_bytes(b"\x00bytecode")
        result = inspect_package(self.root, self.pkg)
        self.assertEqual(result.fingerprint, baseline)
        self.assertTrue(result.approved is False)

    def test_duplicate_key(self):
        path = self.pkg / "manifest.yaml"
        path.write_text(path.read_text() + "\nversion: '2.0.0'\n")
        self.reject("YAML_DUPLICATE_OR_INVALID_KEY")

    def test_alias(self):
        path = self.pkg / "manifest.yaml"
        path.write_text("foo: &v 1\nbar: *v\n")
        self.reject("YAML_ALIAS_FORBIDDEN")

    def test_symlink(self):
        try:
            (self.pkg / "alias.py").symlink_to(self.pkg / "strategy.py")
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege is unavailable")
            raise
        self.reject("UNSAFE_PACKAGE_PATH")

    def test_preset_timeframe(self):
        data = b"parameters:\n  decision_timeframe: M5\n"
        self.contents["config.yaml"] = data
        (self.pkg / "config.yaml").write_bytes(data)
        self.write_manifest()
        self.reject("PRESET_SCOPE_MISMATCH")

    def test_retired_strategy(self):
        self.reject("RETIRED_STRATEGY", retired_ids={"example_strategy"})

    def test_self_approval_not_allowed(self):
        self.manifest["approved"] = True
        self.write_manifest()
        self.reject("INVALID_MANIFEST_SCHEMA")

    def test_resolved_and_short_path_equivalence(self):
        import sys
        res = inspect_package(self.root.resolve(), self.pkg)
        self.assertEqual(res.instrument, "XAUUSD")
        if sys.platform == "win32":
            import ctypes
            buf = ctypes.create_unicode_buffer(512)
            if ctypes.windll.kernel32.GetShortPathNameW(str(self.root), buf, len(buf)):
                short_root = Path(buf.value)
                short_pkg = short_root / "XAUUSD" / "M15_Example"
                self.assertEqual(inspect_package(short_root, self.pkg).fingerprint, res.fingerprint)
                self.assertEqual(inspect_package(self.root, short_pkg).fingerprint, res.fingerprint)
