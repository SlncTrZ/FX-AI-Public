"""PLAT-H05: PlatformAliasStore prepare/validate/commit/rollback + junction acceptance.

Linux tests use real temp dirs and real symlinks. The Windows branch is
exercised with the store's injectable os_name plus a fake junction maker
(a symlink standing in for a junction on Linux); real Windows junction
atomicity is NOT proven here (see PLAT-V09).
"""
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from scripts.release_bundle import Runtime, _is_alias_link

_SPEC = importlib.util.spec_from_file_location(
    "product_installer_alias", Path(__file__).resolve().parent.parent / "scripts" / "first_install.py")
_fi = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_fi)

PlatformAliasStore = _fi.PlatformAliasStore


def _mk_target(base, name):
    target = base / name
    target.mkdir()
    (target / "marker.txt").write_text(name)
    return target


def _symlink_or_junction(link: Path, target: Path):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True, text=True)
    else:
        link.symlink_to(target, target_is_directory=target.is_dir())


def test_prepare_commit_creates_and_replaces_alias(tmp_path):
    store = PlatformAliasStore()
    a, b = _mk_target(tmp_path, "a"), _mk_target(tmp_path, "b")
    link = tmp_path / "current"
    prepared = store.prepare(a, link)
    assert not link.exists() and not link.is_symlink(), "alias must not exist before commit"
    assert _fi._is_alias_link(prepared["tmp"])  # junction on Windows, symlink on POSIX
    assert prepared["tmp"].resolve() == a
    assert json.loads((tmp_path / ".current.alias-commit.json").read_text())["state"] == "prepared"
    store.commit(prepared)
    assert link.resolve() == a
    assert not (tmp_path / ".current.alias-commit.json").exists()
    store.commit(store.prepare(b, link))
    assert link.resolve() == b
    assert a.is_dir() and b.is_dir()


def test_prepare_refuses_real_directory_alias(tmp_path):
    store = PlatformAliasStore()
    target = _mk_target(tmp_path, "target")
    alias = tmp_path / "current"
    alias.mkdir()
    with pytest.raises(ValueError, match="SYMLINK_ALIAS_IS_DIRECTORY"):
        store.prepare(target, alias)


def test_validate_rejects_tampered_temp_and_rollback_keeps_old_alias(tmp_path):
    store = PlatformAliasStore()
    a, b = _mk_target(tmp_path, "a"), _mk_target(tmp_path, "b")
    link = tmp_path / "current"
    store.commit(store.prepare(a, link))
    prepared = store.prepare(b, link)
    tmp = prepared["tmp"]
    tmp.unlink()
    _symlink_or_junction(tmp, a)
    with pytest.raises(ValueError, match="ALIAS_VALIDATION_FAILED"):
        store.validate(prepared)
    store.rollback(prepared)
    assert link.resolve() == a
    assert not tmp.exists() and not tmp.is_symlink()
    assert json.loads((tmp_path / ".current.alias-commit.json").read_text())["state"] == "aborted"


def test_commit_failure_rolls_back_and_keeps_old_alias(tmp_path):
    store = PlatformAliasStore()
    a, b = _mk_target(tmp_path, "a"), _mk_target(tmp_path, "b")
    link = tmp_path / "current"
    store.commit(store.prepare(a, link))
    prepared = store.prepare(b, link)
    with mock.patch.object(os, "replace", side_effect=OSError("simulated rename failure")):
        with pytest.raises(OSError, match="simulated rename failure"):
            store.commit(prepared)
    assert link.resolve() == a
    assert not prepared["tmp"].exists() and not prepared["tmp"].is_symlink()
    assert json.loads((tmp_path / ".current.alias-commit.json").read_text())["state"] == "aborted"


def test_atomic_symlink_wrapper_still_works(tmp_path):
    a, b = _mk_target(tmp_path, "a"), _mk_target(tmp_path, "b")
    link = tmp_path / "current"
    _fi._atomic_symlink(a, link)
    assert link.resolve() == a
    _fi._atomic_symlink(b, link)
    assert link.resolve() == b


def test_windows_make_temp_link_issues_mklink_for_temp_path(tmp_path):
    store = PlatformAliasStore(os_name="nt")
    target = _mk_target(tmp_path, "target")
    tmp = tmp_path / "current.tmp.1"
    with mock.patch.object(subprocess, "run") as run:
        store._make_temp_link(target, tmp)
    run.assert_called_once_with(
        ["cmd", "/c", "mklink", "/J", str(tmp), str(target)],
        check=True, capture_output=True, text=True)


def test_windows_commit_moves_old_alias_aside_without_deleting_it(tmp_path):
    # A single os.replace() cannot replace an existing directory
    # junction/symlink on Windows (WinError 5, CI run 43353252943), so the
    # Windows commit moves the old link aside, renames the prepared pointer
    # in, and removes the aside link. The old alias (and its target) is
    # never deleted; the aside dance is the new contract.
    store = PlatformAliasStore(os_name="nt")
    a, b = _mk_target(tmp_path, "a"), _mk_target(tmp_path, "b")
    link = tmp_path / "current"
    # Seed the alias with the POSIX path (a real symlink stands in for a
    # junction on Linux).
    _symlink_or_junction(link, a)
    events = []
    real_replace = os.replace

    def fake_make_temp_link(target_abs, tmp_link):
        events.append(("make_temp", str(tmp_link)))
        _symlink_or_junction(tmp_link, target_abs)

    def recording_replace(src, dst):
        events.append(("replace", src, dst))
        return real_replace(src, dst)

    with mock.patch.object(store, "_make_temp_link", side_effect=fake_make_temp_link):
        with mock.patch.object(os, "replace", side_effect=recording_replace):
            prepared = store.prepare(b, link)
            assert link.resolve() == a, "old alias must survive prepare"
            store.commit(prepared)
    assert link.resolve() == b
    assert a.is_dir() and (a / "marker.txt").read_text() == "a", "old target must survive"
    assert [e[0] for e in events] == ["make_temp", "replace", "replace"]
    assert events[1][1] == str(link), "first rename moves the old link aside"
    assert events[1][2] != str(link) and events[2][2] == str(link), "second rename installs the new pointer"
    assert not list(tmp_path.glob(".current.old.*")), "aside link must be cleaned up"


def test_windows_commit_restores_old_alias_when_final_rename_fails(tmp_path):
    store = PlatformAliasStore(os_name="nt")
    a, b = _mk_target(tmp_path, "a"), _mk_target(tmp_path, "b")
    link = tmp_path / "current"
    _symlink_or_junction(link, a)
    real_replace = os.replace

    def fake_make_temp_link(target_abs, tmp_link):
        _symlink_or_junction(tmp_link, target_abs)

    calls = []

    def failing_replace(src, dst):
        # The aside dance calls replace twice: link->aside, then tmp->link.
        # Fail only the second call so the restore path is exercised.
        calls.append((src, dst))
        if len(calls) == 2:
            raise OSError("simulated final rename failure")
        return real_replace(src, dst)

    with mock.patch.object(store, "_make_temp_link", side_effect=fake_make_temp_link):
        with mock.patch.object(os, "replace", side_effect=failing_replace):
            prepared = store.prepare(b, link)
            with pytest.raises(OSError, match="simulated final rename failure"):
                store.commit(prepared)
    assert link.resolve() == a, "old alias must be restored after a failed commit"
    assert not prepared["tmp"].exists() and not prepared["tmp"].is_symlink()
    assert json.loads((tmp_path / ".current.alias-commit.json").read_text())["state"] == "aborted"
    assert not list(tmp_path.glob(".current.old.*")), "aside link must be restored, not left behind"


def test_is_alias_link_predicate(tmp_path):
    target = _mk_target(tmp_path, "target")
    link = tmp_path / "current"
    _symlink_or_junction(link, target)
    assert _is_alias_link(link) is True
    assert _is_alias_link(target) is False
    assert _is_alias_link(tmp_path / "plain.txt") is False


def test_runtime_paths_accepts_junction_links(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "fxai"
    venv = tmp_path / "venv"
    db = tmp_path / "journal.db"
    for d in (home, root, venv):
        d.mkdir()
    rt = Runtime(home, root, venv, db)
    targets = {}
    for name in rt.links:
        target = tmp_path / f"bundle-{name}"
        target.mkdir()
        targets[name] = target
        link = mock.Mock()
        link.is_symlink.return_value = False
        link.is_junction.return_value = True
        link.resolve.return_value = target
        rt.links[name] = link
    assert rt.paths() == {name: str(target) for name, target in targets.items()}


def test_runtime_paths_rejects_plain_directories(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "fxai"
    venv = tmp_path / "venv"
    db = tmp_path / "journal.db"
    for d in (home, root, venv):
        d.mkdir()
    rt = Runtime(home, root, venv, db)
    with pytest.raises(RuntimeError, match="RELEASE_ALIASES_REQUIRE_PROVISIONING"):
        rt.paths()
