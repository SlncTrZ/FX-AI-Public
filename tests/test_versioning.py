"""Tag-only release identity and one-step patch sequence policy."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from forex_ai.versioning import (
    VersionPolicyError, assert_release_tag, eligibility, release_tag_or_empty,
    validate_new_tag,
)
from forex_ai.dashboard.server import _release_info


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        stderr=subprocess.STDOUT, text=True,
    ).strip()


def init_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Release Test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "file.txt").write_text("initial")
    git(repo, "add", "file.txt")
    git(repo, "commit", "-qm", "base")
    for version in (1, 2, 3):
        git(repo, "tag", "-a", f"v0.0.{version}", "-m", "legacy tag")
    return repo


def commit(repo, n):
    (repo / "file.txt").write_text(f"change {n}")
    git(repo, "add", "file.txt")
    git(repo, "commit", "-qm", f"fix: small change {n}")


def tag(repo, kind="small"):
    git(repo, "tag", "-a", "v0.0.4", "-m",
        "Release v0.0.4\n\nChange-Type: "+kind+"\nSummary: Verified release policy")


def test_small_changes_require_three_commits_and_exact_annotated_tag(tmp_path):
    repo = init_repo(tmp_path)
    assert eligibility(repo).next_tag == "v0.0.4"
    assert release_tag_or_empty(repo) == "v0.0.3"
    commit(repo, 1)
    assert release_tag_or_empty(repo) == ""
    commit(repo, 2)
    assert eligibility(repo).small_commits == 2
    with pytest.raises(VersionPolicyError, match="VERSION_SMALL_COMMIT_THRESHOLD"):
        validate_new_tag(repo, kind="small", summary="two fixes")
    assert validate_new_tag(repo, kind="major", summary="approved major").next_tag == "v0.0.4"
    commit(repo, 3)
    assert validate_new_tag(repo, kind="small", summary="three fixes").small_commits == 3
    tag(repo)
    assert assert_release_tag(repo) == "v0.0.4"
    assert release_tag_or_empty(repo) == "v0.0.4"
    commit(repo, 4)
    with pytest.raises(VersionPolicyError, match="VERSION_HEAD_NOT_TAGGED"):
        assert_release_tag(repo)


def test_major_change_can_release_after_one_commit_but_requires_metadata(tmp_path):
    repo = init_repo(tmp_path)
    commit(repo, 1)
    assert validate_new_tag(repo, kind="major", summary="major feature").next_tag == "v0.0.4"
    tag(repo, "major")
    assert assert_release_tag(repo) == "v0.0.4"


def test_lightweight_or_wrong_sequence_is_rejected(tmp_path):
    repo = init_repo(tmp_path)
    commit(repo, 1)
    git(repo, "tag", "v0.0.4")
    with pytest.raises(VersionPolicyError, match="VERSION_TAG_NOT_ANNOTATED"):
        assert_release_tag(repo)


def test_dashboard_reads_version_from_manifest_tag_not_release_directory(tmp_path):
    path = tmp_path / "20261031T073520Z-d16dd7c97a73" / "release_manifest.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "release_tag": "v0.0.4",
        "git_sha": "1"*40,
        "release_fingerprint": "f"*64,
        "release_timestamp_utc": "2026-10-31T08:00:00+00:00",
    }))
    data = _release_info(path)
    assert data["version"] == "v0.0.4"
    assert data["git_sha"] == "1"*12
    assert data["fingerprint"] == "f"*12
    path.write_text(json.dumps({"git_sha": "1"*40}))
    assert _release_info(path)["version"] == "UNTAGGED"


def test_owner_approved_v020_series_baseline(tmp_path):
    repo = init_repo(tmp_path)
    commit(repo, 1)
    git(repo, 'tag', '-a', 'v0.2.0', '-m',
        'Release v0.2.0\n\nChange-Type: major\nSummary: Owner approved V3 release')
    assert assert_release_tag(repo) == 'v0.2.0'
    path = tmp_path / 'release_manifest.json'
    path.write_text(json.dumps({'release_tag': 'v0.2.0'}))
    assert _release_info(path)['version'] == 'v0.2.0'
    from scripts.update_policy import version
    assert version('v0.2.0') == (0, 2, 0)
    from scripts.ci_release import _TAG
    assert _TAG.fullmatch('v0.2.0')


def _series_tag(repo, name, *, kind='major', baseline=None):
    message = f'Release {name}\n\nChange-Type: {kind}\nSummary: Owner approved release'
    if baseline is not None:
        message += f'\nSeries-Base: {baseline}'
    git(repo, 'tag', '-a', name, '-m', message)


def _repo_before_v030(tmp_path):
    repo = init_repo(tmp_path)
    commit(repo, 1)
    _series_tag(repo, 'v0.2.0')
    commit(repo, 2)
    _series_tag(repo, 'v0.2.1')
    commit(repo, 3)
    return repo


def test_minor_opening_is_opt_in_and_patch_remains_default(tmp_path):
    repo = _repo_before_v030(tmp_path)
    assert eligibility(repo).next_tag == 'v0.2.2'
    kwargs = {'kind': 'major', 'summary': 'Approved release milestone'}
    assert validate_new_tag(repo, **kwargs).next_tag == 'v0.2.2'
    assert validate_new_tag(repo, **kwargs, open_series='v0.3.0').next_tag == 'v0.3.0'
    for candidate in ('v0.4.0', 'v0.3.1', 'v0.2.0', 'v0.03.0'):
        with pytest.raises(VersionPolicyError, match='VERSION_SERIES_NOT_NEXT'):
            validate_new_tag(repo, **kwargs, open_series=candidate)
    with pytest.raises(VersionPolicyError, match='VERSION_SERIES_REQUIRES_MAJOR'):
        validate_new_tag(repo, kind='small', summary='Cannot open a series', open_series='v0.3.0')


@pytest.mark.parametrize(('name', 'kind', 'baseline', 'reason'), [
    ('v0.4.0', 'major', 'v0.2.1', 'VERSION_SERIES_NOT_NEXT'),
    ('v0.3.1', 'major', 'v0.2.1', 'VERSION_TAG_SEQUENCE_GAP'),
    ('v0.3.0', 'small', 'v0.2.1', 'VERSION_SERIES_REQUIRES_MAJOR'),
    ('v0.3.0', 'major', None, 'VERSION_SERIES_BASE_MISSING'),
    ('v0.3.0', 'major', 'v0.2.0', 'VERSION_SERIES_BASE_MISMATCH'),
])
def test_manual_tag_cannot_bypass_series_policy(tmp_path, name, kind, baseline, reason):
    repo = _repo_before_v030(tmp_path)
    _series_tag(repo, name, kind=kind, baseline=baseline)
    with pytest.raises(VersionPolicyError, match=reason):
        assert_release_tag(repo)


def test_series_opening_and_patch_ancestry_are_preserved(tmp_path):
    repo = _repo_before_v030(tmp_path)
    _series_tag(repo, 'v0.3.0', baseline='v0.2.1')
    assert assert_release_tag(repo) == 'v0.3.0'
    commit(repo, 4)
    _series_tag(repo, 'v0.3.1')
    assert assert_release_tag(repo) == 'v0.3.1'
    assert eligibility(repo).next_tag == 'v0.3.2'
    git(repo, 'checkout', '--detach', 'v0.2.1')
    commit(repo, 5)
    _series_tag(repo, 'v0.3.2')
    with pytest.raises(VersionPolicyError, match='VERSION_TAG_PREDECESSOR_NOT_ANCESTOR'):
        assert_release_tag(repo)


def test_second_series_opening_uses_the_latest_patch_of_the_previous_series(tmp_path):
    repo = _repo_before_v030(tmp_path)
    _series_tag(repo, 'v0.3.0', baseline='v0.2.1')
    commit(repo, 4)
    _series_tag(repo, 'v0.3.1')
    commit(repo, 5)
    assert eligibility(repo).next_series_tag == 'v0.4.0'
    _series_tag(repo, 'v0.4.0', baseline='v0.3.1')
    assert assert_release_tag(repo) == 'v0.4.0'


def test_next_series_is_understood_across_release_consumers(tmp_path):
    from scripts.ci_release import _TAG
    from scripts.update_policy import UpdateBlocked, version

    path = tmp_path / 'release_manifest.json'
    path.write_text(json.dumps({'release_tag': 'v0.3.0'}))
    assert _release_info(path)['version'] == 'v0.3.0'
    assert version('v0.3.0') == (0, 3, 0)
    assert _TAG.fullmatch('v0.3.0')
    for malformed in ('v0.03.0', 'v0.3.01', 'v0.0.0', 'v1.0.0'):
        assert not _TAG.fullmatch(malformed)
        with pytest.raises(UpdateBlocked, match='UPDATE_TAG_INVALID'):
            version(malformed)
