"""Stdlib-only P1C tests; run directly to avoid application conftest imports."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ServiceContractTests(unittest.TestCase):
    def test_gateway_interpreters_and_operator_origin(self):
        for name in ('lan', 'owner'):
            text = (ROOT / 'deploy' / f'forex-ai-{name}-gateway.service').read_text()
            self.assertIn('ExecStart=%h/.venvs/forex-ai-runtime/bin/python ', text)
            self.assertNotIn('Environment=FOREX_AI_OWNER_ORIGIN=', text)


class StagingTests(unittest.TestCase):
    def setUp(self):
        script = ROOT / 'scripts' / 'first_install.py'
        self.assertTrue(script.is_file(), 'missing inert staging entrypoint')
        spec = importlib.util.spec_from_file_location('inert_installer', script)
        assert spec is not None and spec.loader is not None
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.venv = self.base / 'venv'
        self.venv.mkdir()
        (self.venv / 'pyvenv.cfg').write_text('home = fixture\n')
        self.python = self.venv / ('Scripts/python.exe' if __import__('os').name == 'nt' else 'bin/python')
        self.python.parent.mkdir()
        self.python.write_bytes(b'fixture interpreter; never executed')
        self.destination = self.base / 'staging'

    def stage(self, **kwargs):
        kwargs.setdefault("disposable", True)
        return self.installer.stage(source_root=ROOT, stage_root=self.destination,
                                    runtime_venv=self.venv, **kwargs)

    def test_first_stage_reports_only_inert_artifacts(self):
        result = self.stage()
        self.assertEqual(result['status'], 'STAGED_ONLY')
        self.assertEqual(result['enabled_units'], [])
        self.assertEqual(result['started_units'], [])
        self.assertFalse(result['database_touched'])
        expected = {'forex-ai-lan-gateway.service', 'forex-ai-owner-gateway.service'}
        self.assertEqual(set(result['staged_units']), expected)
        self.assertEqual(len(result['seeded_configs']), 14)
        self.assertFalse((self.destination / '.config/systemd').exists())
        for name in expected:
            text = (self.destination / 'units' / name).read_text()
            self.assertIn('ExecStart=%h/.venvs/forex-ai-runtime/bin/python ', text)
        import json
        saved = json.loads((self.destination / 'staging-receipt.json').read_text())
        self.assertEqual(saved, result)
        self.assertEqual(saved['runtime_python'], str(self.python.absolute()))

    def test_stage_requires_explicit_disposable_marker(self):
        with self.assertRaisesRegex(ValueError, 'DISPOSABLE_STAGE_REQUIRED'):
            self.stage(disposable=False)
        self.assertFalse(self.destination.exists())

    def test_rejects_checkout_destination_before_writing(self):
        self.destination = ROOT / 'unsafe-p1c-stage'
        with self.assertRaisesRegex(ValueError, 'STAGE_OVERLAPS_SOURCE'):
            self.stage(disposable=True)
        self.assertFalse(self.destination.exists())

    def test_rejects_symlink_output_before_writing(self):
        self.destination.mkdir()
        outside = self.base / 'outside'
        outside.mkdir()
        try:
            (self.destination / 'config').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('symlink creation privilege unavailable')
        with self.assertRaisesRegex(ValueError, 'SYMLINK_STAGE_PATH'):
            self.stage(disposable=True)
        self.assertEqual(list(outside.iterdir()), [])

    def test_missing_seed_fails_before_any_publication(self):
        self.installer.SEED_CONFIG_FILES += ('missing-required.yaml',)
        with self.assertRaises(FileNotFoundError):
            self.stage(disposable=True)
        self.assertFalse(self.destination.exists())

    def test_activation_is_not_an_api_capability(self):
        with self.assertRaises(TypeError):
            self.stage(disposable=True, activate=True)
        self.assertFalse(self.destination.exists())

    def test_invalid_managed_venv_never_falls_back_to_system_python(self):
        self.python.unlink()
        with self.assertRaisesRegex(ValueError, 'MANAGED_VENV_REQUIRED'):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_concurrent_operator_creation_wins_without_overwrite(self):
        import unittest.mock
        original = self.installer.os.link
        def race(src, dst):
            if dst.name == 'app.yaml':
                dst.write_bytes(b'operator race wins')
            return original(src, dst)
        with unittest.mock.patch.object(self.installer.os, 'link', race):
            result = self.stage()
        self.assertNotIn('app.yaml', result['seeded_configs'])
        self.assertEqual((self.destination / 'config/app.yaml').read_bytes(), b'operator race wins')

    def test_interrupted_repeat_has_no_stale_success_receipt(self):
        import unittest.mock
        self.stage()
        (self.destination / 'config/llm.yaml').unlink()
        with unittest.mock.patch.object(self.installer.os, 'link', side_effect=OSError('fixture interruption')):
            with self.assertRaises(OSError):
                self.stage()
        self.assertFalse((self.destination / 'staging-receipt.json').exists())
        self.stage()
        self.assertTrue((self.destination / 'staging-receipt.json').is_file())

    def test_repeat_preserves_operator_config_and_controls(self):
        self.stage()
        config = self.destination / 'config/app.yaml'
        config.write_bytes(b'operator: TRADING\n')
        db = self.destination / 'forex.db'
        db.write_bytes(b'opaque existing armed operator database')
        unit = self.destination / 'units/forex-ai-owner-gateway.service'
        unit.write_bytes(b'operator unit override')
        result = self.stage()
        self.assertEqual(result['seeded_configs'], [])
        self.assertEqual(config.read_bytes(), b'operator: TRADING\n')
        self.assertEqual(db.read_bytes(), b'opaque existing armed operator database')
        self.assertEqual(unit.read_bytes(), b'operator unit override')

    def test_interrupted_publication_never_leaves_partial_config(self):
        import unittest.mock
        original = self.installer.os.link
        calls = []
        def interrupted(src, dst):
            calls.append(dst)
            if len(calls) == 2:
                raise OSError('fixture interruption before publication')
            return original(src, dst)
        with unittest.mock.patch.object(self.installer.os, 'link', interrupted):
            with self.assertRaises(OSError):
                self.stage()
        self.assertFalse((self.destination / 'staging-receipt.json').exists())
        files = list((self.destination / 'config').iterdir())
        self.assertEqual([p.name for p in files], ['app.yaml'])
        self.assertEqual(files[0].read_bytes(), (ROOT / 'config/app.yaml').read_bytes())
        files[0].write_bytes(b'operator changed after interruption')
        self.stage()
        self.assertEqual(files[0].read_bytes(), b'operator changed after interruption')
        self.assertEqual(len(list((self.destination / 'config').iterdir())), 14)


if __name__ == '__main__':
    unittest.main()
