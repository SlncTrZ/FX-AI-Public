"""Product installer lifecycle tests: install, status, and recover.
Updated: 2026-11-10 12:00.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProductInstallerTests(unittest.TestCase):
    def setUp(self):
        script = ROOT / "scripts" / "first_install.py"
        self.assertTrue(script.is_file(), "missing installer script")
        spec = importlib.util.spec_from_file_location("product_installer", script)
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
        # On Windows, copy the real executable rather than writing dummy text so subprocess CreateProcess succeeds
        import shutil, sys
        shutil.copy2(sys.executable, self.python)
        (self.venv/'pyvenv.cfg').write_text(f'home = {Path(getattr(sys, "_base_executable", sys.executable)).parent}\n')

        # Stage fixture package into venv site-packages so seal() can verify installed source
        site_packages = self.venv / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
        target_pkg = site_packages / "forex_ai"
        shutil.copytree(ROOT / "src/forex_ai", target_pkg)

        self.app_root = self.base / "app"
        import hashlib
        from unittest import mock
        from forex_ai.strategy import package_release as pr_mod
        _orig_validate = pr_mod.validate_release_pin_index
        _pin_sha = hashlib.sha256((ROOT / pr_mod.PIN_INDEX).read_bytes()).hexdigest()
        def _patched_validate(r, rel, **kw):
            if pr_mod.PIN_FIELD not in rel:
                rel = {**rel, pr_mod.PIN_FIELD: _pin_sha}
            return _orig_validate(r, rel, **kw)
        p = mock.patch.object(pr_mod, "validate_release_pin_index", _patched_validate)
        p.start()
        self.addCleanup(p.stop)

    def test_install_creates_full_layout_and_default_controls(self):
        res = self.installer.install(
            source_root=ROOT,
            app_root=self.app_root,
            runtime_venv=self.venv,
        )
        self.assertEqual(res["status"], "INSTALLED")
        self.assertEqual(len(res["installed_configs"]), 14)
        self.assertEqual(res["preserved_configs"], [])
        self.assertTrue(res["database_initialized"])
        self.assertEqual(res["layout"], "flat")
        source_channel = json.loads((ROOT / "config/update-channel.json").read_text(encoding="utf-8"))
        self.assertEqual(
            res["edition_channel"],
            source_channel,
        )
        self.assertTrue((self.app_root / "config" / "update-channel.json").is_file())

        # Layout check
        for sub in ("config", "data", "logs", "units"):
            self.assertTrue((self.app_root / sub).is_dir())

        # Config files check
        for name in self.installer.SEED_CONFIG_FILES:
            self.assertTrue((self.app_root / "config" / name).is_file())

        # Database and default controls check
        db_path = self.app_root / "data" / "forex.db"
        self.assertTrue(db_path.is_file())
        snapshot = json.loads((db_path.parent / "runtime" / "candles_latest.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot["status"], "UNAVAILABLE")
        self.assertEqual(snapshot["symbols"], {})
        timer = self.app_root / "units" / "forex-ai-candle-export.timer"
        self.assertIn("OnUnitActiveSec=60s", timer.read_text(encoding="utf-8"))
        con = sqlite3.connect(db_path)
        try:
            row = con.execute("SELECT armed, kill_switch FROM trading_control_state ORDER BY singleton DESC LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 0)  # armed = 0
            self.assertEqual(row[1], 1)  # kill_switch = 1
        finally:
            con.close()

        # Unit files check
        for unit in self.installer.STAGED_UNIT_ALLOWLIST:
            text = (self.app_root / "units" / unit).read_text(encoding="utf-8")
            self.assertTrue(
                str(self.python.absolute()) in text or self.python.as_posix() in text
            )

        # Receipt check
        receipt_path = self.app_root / "install-receipt.json"
        self.assertTrue(receipt_path.is_file())
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "INSTALLED")

    def test_install_preserves_existing_operator_config_and_database(self):
        # Pre-create app root with operator config and existing database
        (self.app_root / "config").mkdir(parents=True)
        (self.app_root / "data").mkdir(parents=True)
        custom_config = self.app_root / "config" / "app.yaml"
        custom_config.write_text("operator: CUSTOM_TRADING\n", encoding="utf-8")

        existing_db = self.app_root / "data" / "forex.db"
        existing_export = existing_db.parent / "runtime" / "candles_latest.json"
        existing_export.parent.mkdir()
        existing_export.write_text('{"schema_version":1,"status":"OK"}\n', encoding="utf-8")
        con1 = sqlite3.connect(existing_db)
        try:
            con1.execute("CREATE TABLE test_data (val TEXT)")
            con1.execute("INSERT INTO test_data VALUES ('retained')")
            con1.commit()
        finally:
            con1.close()

        res = self.installer.install(
            source_root=ROOT,
            app_root=self.app_root,
            runtime_venv=self.venv,
        )
        self.assertIn("app.yaml", res["preserved_configs"])
        self.assertNotIn("app.yaml", res["installed_configs"])
        self.assertFalse(res["database_initialized"])
        self.assertEqual(custom_config.read_text(encoding="utf-8"), "operator: CUSTOM_TRADING\n")
        self.assertEqual(existing_export.read_text(encoding="utf-8"), '{"schema_version":1,"status":"OK"}\n')

        con2 = sqlite3.connect(existing_db)
        try:
            val = con2.execute("SELECT val FROM test_data").fetchone()[0]
            self.assertEqual(val, "retained")
        finally:
            con2.close()

    def test_status_reports_accurate_health_and_missing_assets(self):
        self.installer.install(source_root=ROOT, app_root=self.app_root, runtime_venv=self.venv)
        stat = self.installer.status(app_root=self.app_root, runtime_venv=self.venv)
        self.assertEqual(stat["status"], "HEALTHY")
        self.assertEqual(stat["missing_configs"], [])
        self.assertEqual(stat["controls"]["armed"], 0)
        self.assertEqual(stat["controls"]["kill_switch"], 1)

        # Simulate missing config
        (self.app_root / "config" / "llm.yaml").unlink()
        stat_missing = self.installer.status(app_root=self.app_root, runtime_venv=self.venv)
        self.assertEqual(stat_missing["status"], "INCOMPLETE")
        self.assertEqual(stat_missing["missing_configs"], ["llm.yaml"])

    def test_recover_restores_missing_configs_without_touching_existing(self):
        self.installer.install(source_root=ROOT, app_root=self.app_root, runtime_venv=self.venv)
        custom_config = self.app_root / "config" / "app.yaml"
        custom_config.write_text("operator: PRESERVED\n", encoding="utf-8")
        (self.app_root / "config" / "risk.yaml").unlink()

        rec = self.installer.recover(source_root=ROOT, app_root=self.app_root, runtime_venv=self.venv)
        self.assertEqual(rec["status"], "RECOVERED")
        self.assertEqual(rec["restored_configs"], ["risk.yaml"])
        self.assertTrue((self.app_root / "config" / "risk.yaml").is_file())
        self.assertEqual(custom_config.read_text(encoding="utf-8"), "operator: PRESERVED\n")

    def test_install_rejects_non_managed_venv(self):
        self.python.unlink()
        with self.assertRaisesRegex(ValueError, "MANAGED_VENV_REQUIRED"):
            self.installer.install(source_root=ROOT, app_root=self.app_root, runtime_venv=self.venv)

    def test_bootstrap_and_verify_all_in_one_provisioning(self):
        import unittest.mock

        ui_src = self.base / "ui_dist"
        ui_src.mkdir()
        (ui_src / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")
        # Match release_manifest.json tag and git_sha
        rel_manifest = json.loads((ROOT / "release_manifest.json").read_text())
        expected_rel_id = rel_manifest.get("release_id", f"{rel_manifest['release_tag']}:{rel_manifest.get('git_sha', rel_manifest.get('release_fingerprint', '0'*40))}")
        (ui_src / "build-integrity.json").write_text(
            json.dumps({"release_id": expected_rel_id}) + "\n",
            encoding="utf-8",
        )
        (ui_src / "assets").mkdir(parents=True, exist_ok=True)
        (ui_src / "assets" / "index.js").write_bytes(f'console.log("{expected_rel_id}");'.encode("utf-8"))

        cfg_dir = self.base / "user_config"
        dt_dir = self.base / "user_data"
        apps_dir = self.base / "apps"
        release_root = apps_dir / "forex-ai" / "releases" / "v0.0.1"

        def fake_venv(*, source_root, runtime_venv, wheel_path=None, base_python=None):
            return {
                "status": "VENV_READY",
                "runtime_venv": str(runtime_venv),
                "runtime_python": str(self.python),
                "created": True,
                "verified_packages": {
                    "forex_ai": "0.0.1",
                    "telethon": "1.45.0",
                    "mt5linux": "1.1.1",
                    "cryptography": "50.0.2",
                },
            }

        def fake_mt5(*, source_root, config_dir, wait_seconds=20, runtime_python=None):
            # PLAT-M08: bootstrap() passes the runtime venv python so the
            # Windows native branch can probe the MetaTrader5 package.
            assert runtime_python is not None, "bootstrap must pass the managed runtime"
            self.assertEqual(Path(runtime_python), self.python)
            pw = Path(config_dir) / "mt5_ui_password"
            pw.write_text("secret_pw\n", encoding="utf-8")
            return {
                "status": "MT5_READY",
                "container": "forex-mt5",
                "volume": "forex-mt5-wineprefix",
                "ports": ["127.0.0.1:18812", "127.0.0.1:8080", "127.0.0.1:5901"],
                "password_file": str(pw),
                "password_generated": True,
                "rpyc_ready": True,
            }

        def fake_telethon(*, source_root, runtime_python, config_dir):
            return {
                "status": "TELETHON_AUTHORIZED",
                "authorized": True,
                "returncode": 0,
            }

        systemd_dir = self.base / "systemd_user"
        # On Windows bootstrap() dispatches to the Task Scheduler adapter
        # instead of provision_systemd; mock it to the same unavailable
        # state so the receipt matches on both platforms.
        windows_mgr = unittest.mock.Mock()
        windows_mgr.provision.return_value = {"status": "SYSTEMD_UNAVAILABLE"}
        with (
            unittest.mock.patch.object(self.installer, "provision_venv", fake_venv),
            unittest.mock.patch.object(self.installer, "provision_mt5", fake_mt5),
            unittest.mock.patch.object(self.installer, "provision_telethon", fake_telethon),
            # systemd is unavailable on the mocked host: on POSIX this is
            # expressed by hiding systemctl (provision_systemd still stages
            # the units into systemd_user_dir before reporting unavailable);
            # on Windows the Task Scheduler adapter is mocked instead.
            unittest.mock.patch.object(self.installer.shutil, "which", lambda cmd: None if cmd == "systemctl" else f"/usr/bin/{cmd}"),
            unittest.mock.patch.object(self.installer, "WindowsServiceManager", return_value=windows_mgr),
            # The gateway host may itself listen on 127.0.0.1:18812; the
            # verify half of this test asserts the MT5-down path, so pin it.
            unittest.mock.patch.object(self.installer, "_tcp_port_open", lambda *a, **k: False),
        ):
            boot = self.installer.bootstrap(
                source_root=ROOT,
                app_root=release_root,
                runtime_venv=self.venv,
                prebuilt_ui_dir=ui_src,
                config_dir=cfg_dir,
                data_dir=dt_dir,
                systemd_user_dir=systemd_dir,
            )
            # PLAT-M06: systemd is unavailable on the mocked host, so the
            # receipt is INSTALLED, never a blanket BOOTSTRAPPED.
            self.assertEqual(boot["status"], "INSTALLED")
            self.assertEqual(
                boot["component_states"],
                {"mt5": "ok", "telethon": "ok", "systemd": "unavailable"},
            )
            self.assertEqual(boot["failed_components"], [])
            self.assertEqual(boot["unready_components"], ["systemd"])
            self.assertEqual(boot["layout"], "flat")
            if os.name != "nt":
                # POSIX stages the units into the systemd user dir; on Windows
                # there is no systemd user dir (Task Scheduler + receipt).
                self.assertTrue((systemd_dir / "forex-ai-dashboard.service").is_file())
            with self.assertRaisesRegex(RuntimeError, "SYSTEMD_TEST_ISOLATION_REQUIRED"):
                self.installer.provision_systemd(units_dir=release_root / "units")
            self.assertEqual(boot["mt5"]["status"], "MT5_READY")
            self.assertEqual(boot["telethon"]["status"], "TELETHON_AUTHORIZED")
            self.assertTrue(boot["install"]["ui_installed"])
            self.assertIn(f"FOREX_AI_OWNER_UI_ROOT={apps_dir / 'forex-ai' / 'current' / 'ui' / 'dist'}", (cfg_dir / "lan-gateway.env").read_text(encoding="utf-8"))
            self.assertIn("FOREX_AI_EXECUTION_ENABLED=0", (cfg_dir / "execution.env").read_text(encoding="utf-8"))
            self.assertTrue((cfg_dir / "telegram.env").is_file())

            # Verify execution units remain explicitly excluded from SAFE_ENABLE_*
            safe_all = set(self.installer.SAFE_ENABLE_SERVICES) | set(self.installer.SAFE_ENABLE_TIMERS)
            for dangerous in self.installer.DISABLED_EXECUTION_UNITS:
                self.assertNotIn(dangerous, safe_all)

            ver = self.installer.verify(
                source_root=ROOT,
                app_root=release_root,
                runtime_venv=self.venv,
                config_dir=cfg_dir,
                data_dir=dt_dir,
                socket_path=self.base / "nonexistent.sock",
            )
            # PLAT-M07: MT5 port closed (pinned) and dashboard socket missing,
            # so verify is DEGRADED even though safe controls hold and the
            # mocked Telethon probe reports AUTHORIZED.
            self.assertEqual(ver["status"], "DEGRADED")
            # safe_controls_enforced is False (verification is read-only, never mutates operator state)
            # safe_controls_observed indicates whether safe defaults hold
            self.assertFalse(ver["safe_controls_enforced"])
            self.assertTrue(ver["safe_controls_observed"])
            self.assertEqual(ver["layers"]["mt5"], "DEGRADED")
            self.assertEqual(ver["layers"]["dashboard"], "DEGRADED")
            self.assertEqual(ver["layers"]["telethon"], "OK")
            self.assertEqual(ver["layers"]["safe_controls"], "OK")



    def test_bootstrap_flat_preserves_explicit_runtime_venv(self):
        """Flat bootstrap installs with the caller's venv even if the receipt omits it."""
        import unittest.mock

        captured = {}

        def fake_venv(*, source_root, runtime_venv, wheel_path=None, base_python=None):
            # Older/simplified callers may return only runtime_python.
            return {"status": "VENV_READY", "runtime_python": str(self.python), "created": False}

        def fake_install(*, source_root, app_root, runtime_venv, **kwargs):
            captured["runtime_venv"] = runtime_venv
            return {"status": "INSTALLED"}

        with (
            unittest.mock.patch.object(self.installer, "provision_venv", fake_venv),
            unittest.mock.patch.object(self.installer, "install", fake_install),
        ):
            boot = self.installer.bootstrap(
                source_root=ROOT, app_root=self.base / "flat_app",
                runtime_venv=self.venv,
                with_mt5=False, with_telethon=False, with_systemd=False,
            )
        self.assertEqual(boot["layout"], "flat")
        self.assertEqual(captured["runtime_venv"], self.venv)

    def test_failed_fresh_release_keeps_existing_aliases(self):
        """A failed seal never switches Core/Owner/Monitor or leaves the venv alias moved."""
        import shutil
        import unittest.mock

        home = self.base / "failhome"
        runtime_root = home / "apps" / "forex-ai"
        old_release = home / "old_release"
        old_release.mkdir(parents=True)
        old_venv = home / "old_venv"
        old_venv.mkdir()
        for name in ("forex-ai", "forex-ai-owner", "forex-ai-monitor"):
            alias = runtime_root.with_name(name) / "current"
            alias.parent.mkdir(parents=True, exist_ok=True)
            self.installer._atomic_symlink(old_release, alias)
        venv_alias = home / ".venvs" / "forex-ai-runtime"
        self.installer._atomic_symlink(old_venv, venv_alias)

        # A UI stamp that cannot match the manifest release id makes seal fail.
        ui_src = home / "bad_ui"
        ui_src.mkdir()
        (ui_src / "index.html").write_text("<html>bad</html>\n", encoding="utf-8")
        (ui_src / "build-integrity.json").write_text(
            json.dumps({"release_id": "v9.9.9:" + "b" * 40}) + "\n", encoding="utf-8")
        (ui_src / "assets").mkdir(parents=True, exist_ok=True)
        (ui_src / "assets" / "index.js").write_text("bad", encoding="utf-8")

        def fake_venv(*, source_root, runtime_venv, wheel_path=None, base_python=None):
            target = Path(runtime_venv)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self.venv, target)
            return {"status": "VENV_READY", "runtime_venv": str(target),
                    "runtime_python": str(target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
                    "created": True, "verified_packages": {}}

        with (
            unittest.mock.patch.object(self.installer, "provision_venv", fake_venv),
            self.assertRaisesRegex(RuntimeError, "RELEASE_FRONTEND_BUILD_ID_MISMATCH"),
        ):
            self.installer.bootstrap(
                source_root=ROOT, app_root=runtime_root, runtime_venv=venv_alias,
                prebuilt_ui_dir=ui_src, config_dir=home / "cfg", data_dir=home / "data",
                with_mt5=False, with_telethon=False, with_systemd=False,
                release_layout=True,
            )

        for name in ("forex-ai", "forex-ai-owner", "forex-ai-monitor"):
            self.assertEqual((runtime_root.with_name(name) / "current").resolve(),
                             old_release.resolve())
        self.assertEqual(venv_alias.resolve(), old_venv.resolve())

    def test_release_layout_rejects_traversal_and_self_links(self):
        """AI-OPS-03: release ids and the venv alias can never escape or self-link."""
        from forex_ai.versioning import _TAG

        self.assertEqual(self.installer._RELEASE_TAG.pattern, _TAG.pattern)

        source = self.base / "layout_source"
        (source / "config").mkdir(parents=True)
        manifest = source / "release_manifest.json"
        runtime_root = self.base / "layout_home" / "apps" / "forex-ai"
        good_alias = self.base / "layout_home" / ".venvs" / "forex-ai-runtime"

        def resolve(alias=good_alias):
            return self.installer.resolve_release_layout(
                runtime_root=runtime_root, source_root=source, venv_alias=alias)

        # A traversal tag is rejected even when the commit SHA is well formed.
        manifest.write_text(json.dumps({"release_tag": "../evil", "git_sha": "a" * 40}))
        with self.assertRaisesRegex(ValueError, "RELEASE_LAYOUT_MANIFEST_INVALID"):
            resolve()
        # A sanitized fallback still rejects traversal segments and hidden names.
        manifest.write_text(json.dumps({"release_id": "../../escape"}))
        with self.assertRaisesRegex(ValueError, "RELEASE_LAYOUT_MANIFEST_INVALID"):
            resolve()

        manifest.write_text(json.dumps({"release_tag": "v0.3.17", "git_sha": "a" * 40}))
        resolved = resolve()
        self.assertEqual(resolved["release_id"], "v0.3.17-aaaaaaaaaaaa")
        self.assertEqual(resolved["release_dir"], runtime_root / "releases" / "v0.3.17-aaaaaaaaaaaa")
        self.assertEqual(resolved["venv_dir"], runtime_root / "venvs" / "v0.3.17-aaaaaaaaaaaa")

        for bad_alias in (
            source / "venv",                       # inside the source tree
            runtime_root / "venvs" / "current",    # inside the product root
            runtime_root / "releases" / "nested",
            runtime_root / "current",              # a Core/Owner/Monitor alias
            runtime_root,                          # the product root itself
        ):
            with self.subTest(alias=bad_alias), \
                    self.assertRaisesRegex(ValueError, "RELEASE_LAYOUT_VENV_ALIAS_INVALID"):
                resolve(alias=bad_alias)

    def test_bootstrap_release_layout_matches_updater_contract(self):
        """AI-OPS-03: fresh install lays out the aliases/venv/channel the updater switches."""
        import shutil
        import unittest.mock

        source_manifest = json.loads((ROOT / "release_manifest.json").read_text(encoding="utf-8"))
        tag = source_manifest["release_tag"]
        sha = source_manifest.get("git_sha") or "0" * 40
        stamp_id = source_manifest.get("release_id") or f"{tag}:{sha}"
        ui_src = self.base / "ui_dist_release"
        ui_src.mkdir()
        (ui_src / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")
        (ui_src / "build-integrity.json").write_text(
            json.dumps({"release_id": stamp_id}) + "\n", encoding="utf-8")
        (ui_src / "assets").mkdir(parents=True, exist_ok=True)
        (ui_src / "assets" / "index.js").write_bytes(f'console.log("{stamp_id}");'.encode())

        runtime_root = self.base / "home" / "apps" / "forex-ai"
        venv_alias = self.base / "home" / ".venvs" / "forex-ai-runtime"
        cfg_dir = self.base / "user_config_release"
        dt_dir = self.base / "user_data_release"

        def fake_venv(*, source_root, runtime_venv, wheel_path=None, base_python=None):
            target = Path(runtime_venv)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self.venv, target)
            return {
                "status": "VENV_READY",
                "runtime_venv": str(target),
                "runtime_python": str(target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")),
                "created": True,
                "verified_packages": {},
            }

        with unittest.mock.patch.object(self.installer, "provision_venv", fake_venv):
            boot = self.installer.bootstrap(
                source_root=ROOT,
                app_root=runtime_root,
                runtime_venv=venv_alias,
                prebuilt_ui_dir=ui_src,
                config_dir=cfg_dir,
                data_dir=dt_dir,
                with_mt5=False,
                with_telethon=False,
                with_systemd=False,
                release_layout=True,
            )

        self.assertEqual(boot["status"], "INSTALLED")
        self.assertEqual(boot["layout"], "release")
        release_dir = Path(boot["release_dir"])
        venv_dir = self.base / "home" / "apps" / "forex-ai" / "venvs" / boot["release_id"]
        self.assertEqual(release_dir, runtime_root / "releases" / boot["release_id"])
        self.assertEqual(Path(boot["venv_target"]), venv_dir)

        # Core/Owner/Monitor current aliases all point at the installed release.
        for alias in (runtime_root / "current",
                      runtime_root.with_name("forex-ai-owner") / "current",
                      runtime_root.with_name("forex-ai-monitor") / "current"):
            self.assertTrue(self.installer._is_alias_link(alias), alias)
            self.assertEqual(alias.resolve(), release_dir.resolve())

        # The stable managed-venv alias is what the updater switches in place.
        self.assertTrue(self.installer._is_alias_link(venv_alias))
        self.assertEqual(venv_alias.resolve(), venv_dir.resolve())
        self.assertEqual(Path(boot["venv"]["runtime_venv"]), venv_alias)
        self.assertEqual(Path(boot["venv"]["runtime_python"]),
                         venv_alias / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))

        # The release carries its edition channel and the receipt records it.
        channel = json.loads((release_dir / "config" / "update-channel.json").read_text(encoding="utf-8"))
        source_channel = json.loads((ROOT / "config/update-channel.json").read_text(encoding="utf-8"))
        self.assertEqual(channel, source_channel)
        self.assertEqual(boot["install"]["layout"], "release")
        self.assertEqual(boot["install"]["edition_channel"], channel)

        # Units pin the stable aliases, not a versioned staging path.
        owner_alias = runtime_root.with_name("forex-ai-owner") / "current"
        owners = (release_dir / "units" / "forex-ai-owner-gateway.service").read_text(encoding="utf-8")
        self.assertIn(str(owner_alias), owners)
        self.assertIn(venv_alias.as_posix(), owners)
        self.assertNotIn(venv_dir.as_posix(), owners)

        bundle_path = release_dir / "release_bundle.json"
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        self.assertEqual(bundle["release_id"], stamp_id)
        self.assertEqual(bundle["release_tag"], tag)
        self.assertEqual(bundle["git_sha"], sha)

        if os.name != "nt" and source_manifest.get("git_sha") and sha != "0" * 40:
            # Windows uses directory junctions; is_symlink() is POSIX-only, and
            # the scheduled updater is a Linux path (deploy_local.sh/update_policy).
            from scripts.update_policy import decide

            self.assertEqual(
                decide(home=self.base, runtime_root=runtime_root, runtime_venv=venv_alias,
                       target_tag=tag, target_sha=sha),
                "ALREADY_CURRENT",
            )

    def test_bootstrap_status_taxonomy(self):
        """PLAT-M06: bootstrap receipts distinguish OPERATIONAL / INSTALLED / PARTIAL."""
        import unittest.mock

        def fake_venv(*, source_root, runtime_venv, wheel_path=None, base_python=None):
            return {"status": "VENV_READY", "runtime_venv": str(runtime_venv),
                    "runtime_python": str(self.python), "created": False,
                    "verified_packages": {}}

        def fake_install(*, source_root, app_root, runtime_venv, **kwargs):
            return {"status": "INSTALLED", "app_root": str(app_root)}

        def fake_component(status):
            def fake(*args, **kwargs):
                return {"status": status}
            return fake

        cases = [
            ("MT5_READY", "TELETHON_AUTHORIZED", "SYSTEMD_PROVISIONED", {}, "OPERATIONAL", []),
            ("MT5_START_FAILED", "TELETHON_AUTHORIZED", "SYSTEMD_PROVISIONED", {}, "PARTIAL", ["mt5"]),
            ("MT5_BOOTING", "TELETHON_AUTHORIZED", "SYSTEMD_PROVISIONED", {}, "PARTIAL", ["mt5"]),
            ("MT5_READY", "TELETHON_AUTHORIZED", "SYSTEMD_PARTIAL", {}, "PARTIAL", ["systemd"]),
            ("DOCKER_UNAVAILABLE", "TELETHON_CREDENTIALS_MISSING", "SYSTEMD_UNAVAILABLE", {}, "INSTALLED", []),
            ("SKIPPED", "SKIPPED", "SKIPPED",
             {"with_mt5": False, "with_telethon": False, "with_systemd": False}, "INSTALLED", []),
        ]
        for mt5, telethon, systemd, flags, expected, failed in cases:
            with (
                self.subTest(expected=expected),
                unittest.mock.patch.object(self.installer, "provision_venv", fake_venv),
                unittest.mock.patch.object(self.installer, "install", fake_install),
                unittest.mock.patch.object(self.installer, "provision_mt5", fake_component(mt5)),
                unittest.mock.patch.object(self.installer, "provision_telethon", fake_component(telethon)),
                # bootstrap() dispatches through provision_services (which
                # picks the systemd adapter on POSIX and the Task Scheduler
                # adapter on Windows), so the taxonomy mock must sit there:
                # mocking provision_systemd is bypassed on Windows.
                unittest.mock.patch.object(self.installer, "provision_services", fake_component(systemd)),
            ):
                boot = self.installer.bootstrap(
                    source_root=ROOT, app_root=self.base / "app2",
                    runtime_venv=self.venv, **flags,
                )
                self.assertIn(boot["status"], {"OPERATIONAL", "INSTALLED", "PARTIAL"})
                self.assertNotIn(boot["status"], {"BOOTSTRAPPED", "READY_FOR_TRADING"})
                self.assertEqual(boot["status"], expected)
                self.assertEqual(boot["failed_components"], failed)

    def test_verify_layers_require_mt5_dashboard_and_telethon(self):
        """PLAT-M07: VERIFIED needs every REQUIRED layer OK; failures are per-layer."""
        import unittest.mock

        self.installer.install(source_root=ROOT, app_root=self.app_root, runtime_venv=self.venv)
        sock = self.base / "dash.sock"
        sock.write_bytes(b"")

        def run_verify(*, mt5_open, telethon_status, probes_ok, ipc_status='MT5_READY'):
            def fake_telethon(*, source_root, runtime_python, config_dir):
                return {"status": telethon_status,
                        "authorized": telethon_status == "TELETHON_AUTHORIZED"}

            def fake_probe(socket_path, route, host_header="localhost:8765"):
                return {"route": route, "http_status": 200 if probes_ok else 500, "ok": probes_ok}

            def fake_loopback(route, *, port, token=None):
                return {"route": route, "http_status": 200 if probes_ok else 500, "ok": probes_ok}

            with (
                unittest.mock.patch.object(self.installer, "provision_telethon", fake_telethon),
                unittest.mock.patch.object(self.installer, "_tcp_port_open", lambda *a, **k: mt5_open),
                unittest.mock.patch.object(self.installer, "_mt5_ipc_status", return_value=ipc_status),
                unittest.mock.patch.object(self.installer, "_probe_unix_http", fake_probe),
                # On Windows verify() probes the dashboard over loopback TCP
                # instead of the Unix socket; the same fake answers both.
                unittest.mock.patch.object(self.installer, "_probe_loopback_http", fake_loopback),
            ):
                return self.installer.verify(
                    source_root=ROOT, app_root=self.app_root, runtime_venv=self.venv,
                    socket_path=sock,
                )

        ver = run_verify(mt5_open=True, telethon_status="TELETHON_AUTHORIZED", probes_ok=True)
        self.assertEqual(ver["status"], "VERIFIED")
        self.assertEqual(ver["layers"], {"base": "OK", "safe_controls": "OK", "mt5": "OK",
                                         "telethon": "OK", "dashboard": "OK", "api": "OK"})

        ver = run_verify(mt5_open=False, telethon_status="TELETHON_AUTHORIZED", probes_ok=True)
        self.assertEqual(ver["status"], "DEGRADED")
        self.assertEqual(ver["layers"]["mt5"], "DEGRADED")

        for status in ('MT5_IPC_UNAVAILABLE', 'MT5_ACCOUNT_LOGIN_PENDING'):
            ver = run_verify(mt5_open=True, telethon_status='TELETHON_AUTHORIZED',
                             probes_ok=True, ipc_status=status)
            self.assertTrue(ver['mt5_rpyc_port_open'])
            self.assertEqual(ver['mt5_status'], status)
            self.assertEqual(ver['status'], 'DEGRADED')

        ver = run_verify(mt5_open=True, telethon_status="TELETHON_SESSION_MISSING", probes_ok=True)
        self.assertEqual(ver["status"], "DEGRADED")
        self.assertEqual(ver["layers"]["telethon"], "DEGRADED")

        ver = run_verify(mt5_open=True, telethon_status="TELETHON_CREDENTIALS_MISSING", probes_ok=True)
        self.assertEqual(ver["status"], "VERIFIED")
        self.assertEqual(ver["layers"]["telethon"], "SKIPPED")


if __name__ == "__main__":
    unittest.main()
