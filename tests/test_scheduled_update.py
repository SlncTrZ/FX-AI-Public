from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.journal.db import initialize
from scripts import release_account_preflight as preflight
from scripts import scheduled_update as update

SHA = "a" * 40
TAG = "v0.3.13"


def test_stable_release_and_exact_annotated_ref_are_required():
    release = {"tagName": TAG, "isDraft": False, "isPrerelease": False}
    assert update.stable_tag(release) == TAG
    for change in ({"isDraft": True}, {"isPrerelease": True}, {"tagName": "main"}):
        with pytest.raises(update.UpdateBlocked, match="SCHEDULED_RELEASE_NOT_STABLE"):
            update.stable_tag({**release, **change})
    ref = f"refs/tags/{TAG}"
    assert update.peeled_sha(TAG, f"{'b' * 40}\t{ref}\n{SHA}\t{ref}^{{}}\n") == SHA
    with pytest.raises(update.UpdateBlocked, match="SCHEDULED_TAG_NOT_ANNOTATED"):
        update.peeled_sha(TAG, f"{SHA}\t{ref}\n")


def test_only_exact_archive_and_checksum_are_accepted():
    name = f"fx-ai-{TAG}-{SHA[:12]}.tar.gz"
    good = [{"name": name, "size": 1024}, {"name": name + ".sha256", "size": 100}]
    assert update.archive_name(TAG, SHA, good) == name
    for assets in (good[:1], good + good[:1], [good[0], {**good[1], "size": 99999}]):
        with pytest.raises(update.UpdateBlocked, match="SCHEDULED_RELEASE_ASSETS_INVALID"):
            update.archive_name(TAG, SHA, assets)


def test_schedule_skips_older_release_and_fails_closed_on_current_tag_conflict():
    assert update.should_stage("v0.3.12", "b" * 40, TAG, SHA)
    assert not update.should_stage(TAG, SHA, TAG, SHA)
    assert not update.should_stage("v0.3.14", "b" * 40, TAG, SHA)
    with pytest.raises(update.UpdateBlocked, match="UPDATE_IMMUTABLE_TAG_CONFLICT"):
        update.should_stage(TAG, "b" * 40, TAG, SHA)


def test_deploy_uses_verified_artifact_and_strips_ambient_package_opt_in(tmp_path, monkeypatch):
    captured = {}
    def run(*args, **kwargs):
        captured.update(command=args[0], **kwargs)
        return subprocess.CompletedProcess(args[0], 0)
    monkeypatch.setattr(update.subprocess, "run", run)
    wheel = tmp_path / "fx.whl"
    update.deploy(tmp_path, {"wheel": str(wheel), "wheel_sha256": SHA}, {
        "FOREX_AI_ACCEPT_PACKAGE_UPGRADE": "1", "GH_TOKEN": "fixture-only",
    })
    assert captured["command"][-1] == "update"
    assert captured["env"]["FOREX_AI_SCHEDULED_UPDATE"] == "1"
    assert captured["env"]["FOREX_AI_MANUAL_UPDATE"] == "0"
    assert captured["env"]["FOREX_AI_RELEASE_WHEEL_PATH"] == str(wheel)
    assert captured["env"]["FOREX_AI_RELEASE_REQUIRE_SYNC"] == "1"
    assert "GH_TOKEN" not in captured["env"]
    assert captured["env"]["FOREX_AI_ACCEPT_PACKAGE_UPGRADE"] == "0"


@pytest.mark.parametrize(("armed", "mode", "positions", "pending", "reason"), [
    (0, 0, [], [], None),
    (1, 0, [], [], None),
    (1, 0, [{}], [], None),
    (0, 2, [], [], "SCHEDULED_UPDATE_DEMO_REQUIRED"),
    (0, 0, [{}], [], None),
    (0, 0, [], [{}], None),
    (0, 0, None, [], "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
    (0, 0, [], None, "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
])
def test_scheduled_preflight_cannot_disable_controls_or_assume_flat(
    tmp_path, monkeypatch, armed, mode, positions, pending, reason,
):
    db = tmp_path / "runtime.db"
    initialize(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute("INSERT OR REPLACE INTO trading_control_state(singleton,armed,updated_at_utc) VALUES(1,?,?)",
                    (armed, "2026-12-10T00:00:00+00:00"))
        con.commit()
    account = {"login": 1, "server": "fixture", "currency": "USD", "trade_mode": mode}
    broker = SimpleNamespace(connect=lambda: True, account_info=lambda: account, close=lambda: None,
                             positions=lambda: positions, active_orders=lambda: pending)
    monkeypatch.setattr(preflight, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(preflight, "MT5Client", lambda _: broker)
    monkeypatch.setattr(preflight, "account_matches", lambda _: True)
    if reason:
        with pytest.raises(RuntimeError, match=reason):
            preflight.verify_scheduled_preflight(db)
    else:
        assert preflight.verify_scheduled_preflight(db) == {
            "observed_positions": len(positions), "observed_pending": len(pending)}
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT armed FROM trading_control_state").fetchone() == (armed,)


def test_missing_journal_is_not_created_or_treated_as_empty(tmp_path):
    db = tmp_path / "missing.db"
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE"):
        preflight.verify_scheduled_preflight(db)
    assert not db.exists()


class _SequencedBroker:
    """Fixture broker whose account_info answer can change between reads."""

    def __init__(self, *, connected, accounts, positions, pending):
        self._connected = connected
        self._accounts = accounts
        self._positions = positions
        self._pending = pending
        self._reads = 0
        self.closed = False

    def connect(self):
        return self._connected

    def account_info(self):
        account = self._accounts[min(self._reads, len(self._accounts) - 1)]
        self._reads += 1
        return account

    def positions(self):
        return self._positions

    def active_orders(self):
        return self._pending

    def close(self):
        self.closed = True


def _manual_db(tmp_path: Path) -> Path:
    db = tmp_path / "runtime.db"
    initialize(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT OR REPLACE INTO trading_control_state(singleton,armed,updated_at_utc) VALUES(1,0,?)",
            ("2026-12-10T00:00:00+00:00",),
        )
        con.commit()
    return db


@pytest.mark.parametrize(("connected", "accounts", "bound", "positions", "pending", "reason"), [
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}], True, [], [], None),
    # Manual UPDATE NOW also accepts bound live accounts.
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 2}], True, [], [], None),
    # A disarmed runtime must not silently pass an offline manual update.
    (False, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}], True, [], [],
     "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
    (True, [None], True, [], [], "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}], False, [], [],
     "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}], True, [{}], [], None),
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 2}], True, [], [{}], None),
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}], True, [], None,
     "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
    # An inventory that spans an account switch is not evidence for the bound account.
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0},
            {"login": 2, "server": "fx", "currency": "USD", "trade_mode": 0}], True, [], [],
     "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
    (True, [{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}], True, None, [],
     "SCHEDULED_UPDATE_BROKER_UNVERIFIED"),
])
def test_manual_preflight_requires_broker_binding_and_readable_inventory(
    tmp_path, monkeypatch, connected, accounts, bound, positions, pending, reason,
):
    db = _manual_db(tmp_path)
    broker = _SequencedBroker(connected=connected, accounts=accounts, positions=positions, pending=pending)
    monkeypatch.setattr(preflight, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(preflight, "MT5Client", lambda _: broker)
    monkeypatch.setattr(preflight, "account_matches", lambda _: bound)
    if reason:
        with pytest.raises(RuntimeError, match=reason):
            preflight.verify_manual_update_preflight(db)
    else:
        assert preflight.verify_manual_update_preflight(db) == {
            "observed_positions": len(positions), "observed_pending": len(pending)}
    assert broker.closed


def test_manual_preflight_stops_before_broker_on_unresolved_journal(tmp_path, monkeypatch):
    db = _manual_db(tmp_path)
    with closing(sqlite3.connect(db)) as con:
        con.execute("""INSERT INTO order_intents_v1
            (intent_id, candidate_id, idempotency_key, symbol, side, volume, entry,
             stop_loss, take_profit, state, created_at_utc, filled_volume, updated_at_utc)
            VALUES ('i-1','c-1','k-1','EURUSD','BUY','0.01','1','0.9','1.1','SEND_STARTED',
                    '2026-12-10T00:00:00+00:00','0','2026-12-10T00:00:00+00:00')""")
        con.commit()
    monkeypatch.setattr(preflight, "MT5Client", lambda _: pytest.fail("broker must not be touched"))
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_UNRESOLVED_EXECUTION"):
        preflight.verify_manual_update_preflight(db)


def test_manual_preflight_missing_journal_is_not_created(tmp_path):
    db = tmp_path / "missing.db"
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE"):
        preflight.verify_manual_update_preflight(db)
    assert not db.exists()


def test_timer_is_opt_in_local_time_and_outside_cutover_worker_glob():
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    timer = deploy / "fx-ai-auto-update.timer"
    body = timer.read_text()
    assert "OnCalendar=Sun *-*-* 03:00:00 Asia/Ho_Chi_Minh" in body
    assert "Persistent=false" in body
    assert not timer.match("forex-ai-*.timer")


def test_direct_https_release_check_supports_public_token_free_and_annotated_tags():
    import httpx

    tag = "v0.3.15"
    tag_obj = "c" * 40
    commit_sha = "d" * 40
    archive = f"fx-ai-{tag}-{commit_sha[:12]}.tar.gz"
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        p = request.url.path
        if p == "/repos/SlncTrZ/FX-AI-Public/releases/latest":
            return httpx.Response(200, json={
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
                "assets": [
                    {"name": archive, "size": 2048, "browser_download_url": f"https://github.com/SlncTrZ/FX-AI-Public/releases/download/{tag}/{archive}"},
                    {"name": archive + ".sha256", "size": 90, "browser_download_url": f"https://github.com/SlncTrZ/FX-AI-Public/releases/download/{tag}/{archive}.sha256"},
                ],
            })
        if p == f"/repos/SlncTrZ/FX-AI-Public/git/ref/tags/{tag}":
            return httpx.Response(200, json={"object": {"type": "tag", "sha": tag_obj}})
        if p == f"/repos/SlncTrZ/FX-AI-Public/git/tags/{tag_obj}":
            return httpx.Response(200, json={"object": {"type": "commit", "sha": commit_sha}})
        return httpx.Response(404, json={"message": "not found"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        info = update.check_remote_release("SlncTrZ/FX-AI-Public", token=None, client=client)
    assert info["tag"] == tag
    assert info["sha"] == commit_sha
    assert info["archive"] == archive
    assert seen_auth == [None, None, None]


@pytest.mark.parametrize(("manual", "scheduled", "manual_flag"), [
    (True, "0", "1"),
    (False, "1", "0"),
])
def test_activation_passes_one_explicit_updater_lane_signal(tmp_path, monkeypatch, manual, scheduled, manual_flag):
    home = tmp_path / "home"
    home.mkdir()
    runtime_root = home / "apps/forex-ai"
    runtime_venv = home / ".venvs/forex-ai-runtime"
    python = runtime_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("")
    verified = tmp_path / "verified"
    ui = verified / "dashboard/ui/dist"
    ui.mkdir(parents=True)
    stamp = json.dumps({"release_id": f"{TAG}:{SHA}"})
    (ui / "build-integrity.json").write_text(stamp)
    captured: dict = {}

    def fake_run(command, **kwargs):
        if "activate" in command:
            captured.update(command=command, **kwargs)
            output = json.dumps({"observed_positions": 1, "observed_pending": 2, "paths": {}})
            return subprocess.CompletedProcess(command, 0, stdout=f"plan\n{output}\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(update, "decide", lambda **_: "UPDATE_REQUIRED")
    monkeypatch.setattr(update, "_validate_effective_policies",
                        lambda *_: (tmp_path / "s.json", tmp_path / "o.json", tmp_path / "a.json"))
    monkeypatch.setattr(preflight, "verify_manual_update_preflight", lambda _: None)
    monkeypatch.setattr(preflight, "verify_scheduled_preflight", lambda _: None)
    monkeypatch.setattr(update.subprocess, "check_output", lambda *a, **k: str(python))
    monkeypatch.setattr(update.subprocess, "run", fake_run)

    counts = update.activate_verified_release(
        verified,
        {"wheel": str(tmp_path / "fx.whl"), "wheel_sha256": SHA},
        tag=TAG,
        sha=SHA,
        home=home,
        runtime_root=runtime_root,
        runtime_venv=runtime_venv,
        db_path=home / "forex.db",
        manual=manual,
    )

    for layout in ("dashboard/ui/dist", "ui/dist"):
        assert (captured["cwd"] / layout / "build-integrity.json").read_text() == stamp
    assert counts == {"observed_positions": 1, "observed_pending": 2}
    # The child owns the fence and may still be rolling back after five minutes.
    assert captured.get('timeout') is None
    assert captured["env"]["FOREX_AI_SCHEDULED_UPDATE"] == scheduled
    assert captured["env"]["FOREX_AI_MANUAL_UPDATE"] == manual_flag
    assert not (captured["env"]["FOREX_AI_SCHEDULED_UPDATE"] == "1"
                and captured["env"]["FOREX_AI_MANUAL_UPDATE"] == "1")


@pytest.mark.parametrize('reference', [None, 'fence', 'core', 'venv'])
def test_activation_error_cleans_only_unreferenced_stages(tmp_path, monkeypatch, reference):
    from forex_ai.release_identity import cutover_marker

    verified, root = tmp_path / 'verified', tmp_path / 'runtime'
    verified.mkdir()
    monkeypatch.setattr(update, 'decide', lambda **kw: 'UPDATE_REQUIRED')
    monkeypatch.setattr(update, '_validate_effective_policies', lambda *_: (tmp_path,) * 3)
    monkeypatch.setattr(preflight, 'verify_scheduled_preflight', lambda _: {})
    monkeypatch.setattr(update.subprocess, 'check_output', lambda *a, **kw: 'python')

    def stage(command, **kw):
        if 'venv' in command:
            Path(command[-1]).mkdir()

    def fail(command, *, cwd, env):
        assert cwd.is_dir() and Path(command[-1]).is_dir()
        if reference == 'fence':
            cutover_marker(tmp_path).write_text('{}')
        elif reference:
            target = cwd if reference == 'core' else Path(command[-1])
            monkeypatch.setattr(update, '_active_paths', lambda *_: (target,))
        raise RuntimeError('activation failed')

    monkeypatch.setattr(update.subprocess, 'run', stage)
    monkeypatch.setattr(update, '_run_release_activation', fail)
    with pytest.raises(RuntimeError, match='activation failed'):
        update.activate_verified_release(verified, {'wheel': 'test.whl'}, tag=TAG, sha=SHA,
            home=tmp_path, runtime_root=root, runtime_venv=tmp_path / 'active', db_path=tmp_path / 'db')
    for folder in ('releases', 'venvs'):
        assert len(list((root / folder).iterdir())) == int(reference is not None)


def test_owner_gateway_fallback_only_for_missing_same_release_stamp(tmp_path, monkeypatch):
    from scripts.owner_gateway import _owner_ui_root

    root = tmp_path.resolve()
    dashboard = root / "dashboard/ui/dist"
    dashboard.mkdir(parents=True)
    legacy = root / "ui/dist"
    monkeypatch.setenv("FOREX_AI_OWNER_UI_ROOT", str(legacy))
    assert _owner_ui_root(root) == legacy
    (dashboard / "build-integrity.json").write_text("{}")
    assert _owner_ui_root(root) == dashboard
    legacy.mkdir(parents=True)
    (legacy / "build-integrity.json").write_text("invalid")
    assert _owner_ui_root(root) == legacy
    other = root / "other/ui/dist"
    monkeypatch.setenv("FOREX_AI_OWNER_UI_ROOT", str(other))
    assert _owner_ui_root(root) == other


@pytest.mark.parametrize("manual", [False, True])
def test_updated_status_persists_observed_inventory(tmp_path, monkeypatch, manual):
    root = tmp_path / "apps/forex-ai"
    venv = tmp_path / "venv"
    aliases = {root / "current", root.with_name("forex-ai-owner") / "current",
               root.with_name("forex-ai-monitor") / "current", venv}
    for path in aliases:
        path.mkdir(parents=True)
    monkeypatch.setenv("FOREX_AI_RUNTIME_ROOT", str(root))
    monkeypatch.setenv("FOREX_AI_RUNTIME_VENV", str(venv))
    monkeypatch.setattr(Path, "is_symlink", lambda path: path in aliases)
    bundles = iter([{"release_tag": "v0.3.12", "git_sha": "b" * 40}, {"release_id": f"{TAG}:{SHA}"}])
    monkeypatch.setattr(update, "verify_artifacts", lambda *_: next(bundles))
    monkeypatch.setattr(update, "decide", lambda **_: "ALREADY_CURRENT")
    monkeypatch.setattr(update, "load_channel_config", lambda _: {"repository": "fixture", "requires_token": False})
    monkeypatch.setattr(update, "check_remote_release", lambda *a, **kw: {
        "tag": TAG, "sha": SHA, "archive": "bundle",
        "assets": [{"name": name, "size": 1} for name in ("bundle", "bundle.sha256")]})
    monkeypatch.setattr(update, "_download_asset", lambda *_: None)
    monkeypatch.setattr(update.ci_release, "verify", lambda *_: {})
    counts = {"observed_positions": 2, "observed_pending": 1}
    monkeypatch.setattr(update, "activate_verified_release", lambda *a, **kw: counts)
    result = update.run(tmp_path, token="", manual=manual)
    status = json.loads((tmp_path / ".local/state/forex-ai/last-auto-update.json").read_text())
    for payload in (result, status):
        assert payload["status"] == "UPDATED"
        assert counts.items() <= payload.items()
