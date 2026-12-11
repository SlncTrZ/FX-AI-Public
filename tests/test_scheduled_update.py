from __future__ import annotations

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
    assert captured["env"]["FOREX_AI_RELEASE_WHEEL_PATH"] == str(wheel)
    assert captured["env"]["FOREX_AI_RELEASE_REQUIRE_SYNC"] == "1"
    assert "GH_TOKEN" not in captured["env"]
    assert captured["env"]["FOREX_AI_ACCEPT_PACKAGE_UPGRADE"] == "0"


@pytest.mark.parametrize(("armed", "mode", "positions", "pending", "reason"), [
    (0, 0, [], [], None),
    (1, 0, [], [], None),
    (1, 0, [{}], [], "SCHEDULED_UPDATE_BROKER_EXPOSURE"),
    (0, 2, [], [], "SCHEDULED_UPDATE_DEMO_REQUIRED"),
    (0, 0, [{}], [], "SCHEDULED_UPDATE_BROKER_EXPOSURE"),
    (0, 0, [], [{}], "SCHEDULED_UPDATE_BROKER_EXPOSURE"),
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
        preflight.verify_scheduled_preflight(db)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT armed FROM trading_control_state").fetchone() == (armed,)


def test_missing_journal_is_not_created_or_treated_as_empty(tmp_path):
    db = tmp_path / "missing.db"
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE"):
        preflight.verify_scheduled_preflight(db)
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
