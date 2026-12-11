"""Offline dependency-lock verifier tests; no application imports or integrations."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LockVerificationTests(unittest.TestCase):
    def test_rejects_changed_artifact_bytes(self):
        path = ROOT / 'scripts' / 'verify_dependency_lock.py'
        self.assertTrue(path.is_file(), 'dedicated artifact verifier is missing')
        spec = importlib.util.spec_from_file_location('lock_verifier', path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / 'artifact.whl'
            artifact.write_bytes(b'changed bytes')
            with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                module.verify_artifact(artifact, '0' * 64)

    def test_closure_honors_target_markers_and_rejects_missing_or_wrong_pins(self):
        path = ROOT / 'scripts' / 'verify_dependency_lock.py'
        spec = importlib.util.spec_from_file_location('closure_verifier', path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, 'verify_closure'), 'marker-aware closure verifier missing')
        metadata = {'root': ['child>=2; sys_platform == "win32"']}
        linux = {'sys_platform': 'linux'}
        windows = {'sys_platform': 'win32'}
        self.assertEqual(module.verify_closure({'root': '1'}, metadata, linux), [])
        self.assertIn('missing child', module.verify_closure({'root': '1'}, metadata, windows)[0])
        self.assertIn('incompatible child', module.verify_closure({'root': '1', 'child': '1'}, metadata, windows)[0])
        self.assertEqual(module.verify_closure({'root': '1', 'child': '2'}, metadata, windows), [])

    def test_verifies_downloaded_wheel_metadata_closure_without_importing_packages(self):
        import hashlib
        import zipfile
        path = ROOT / 'scripts' / 'verify_dependency_lock.py'
        spec = importlib.util.spec_from_file_location('target_verifier', path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, 'verify_target'), 'downloaded target verifier missing')
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            wheel = folder / 'root-1-py3-none-any.whl'
            with zipfile.ZipFile(wheel, 'w') as archive:
                archive.writestr('root-1.dist-info/METADATA',
                                 'Name: root\nVersion: 1\nRequires-Python: >=3.12\n'
                                 'Requires-Dist: child>=2; sys_platform == "win32"\n')
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            lock = folder / 'requirements.lock'
            lock.write_text('root==1 --hash=sha256:' + digest + '\n')
            self.assertEqual(module.verify_target(lock, folder, 'linux')['packages'], 1)
            with self.assertRaisesRegex(ValueError, 'missing child'):
                module.verify_target(lock, folder, 'windows')


if __name__ == '__main__':
    unittest.main()
