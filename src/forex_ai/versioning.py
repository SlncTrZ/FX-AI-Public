"""Tag-first release versions for Forex-AI.

A commit is provenance, not a displayed version. A patch is the default; a new
minor series starts at .0 only by explicit major-release selection.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

_TAG = re.compile(r"^v0\.(?:0\.[1-9][0-9]*|[1-9][0-9]*\.(?:0|[1-9][0-9]*))$")
_LAST_LEGACY_MINOR = 2


class VersionPolicyError(RuntimeError):
    """Release cannot proceed because tag version policy is not satisfied."""


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE,
            timeout=12,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise VersionPolicyError("VERSION_GIT_UNAVAILABLE") from exc


def _tags(repo: Path) -> list[str]:
    values = _git(repo, "tag", "--list", "v0.*.*").splitlines()
    result = [item for item in values if _TAG.fullmatch(item)]
    return sorted(result, key=lambda item: tuple(map(int, item[1:].split("."))))


def _tag_commit(repo: Path, tag: str) -> str:
    return _git(repo, "rev-list", "-n", "1", tag)


def _tag_message(repo: Path, tag: str) -> str:
    if _git(repo, "cat-file", "-t", "refs/tags/" + tag) != "tag":
        raise VersionPolicyError("VERSION_TAG_NOT_ANNOTATED")
    body = _git(repo, "cat-file", "-p", "refs/tags/" + tag)
    return body.partition("\n\n")[2]


def _metadata(repo: Path, tag: str) -> tuple[str, str]:
    message = _tag_message(repo, tag)
    kinds = re.findall(r"(?m)^Change-Type: (major|small)$", message)
    summaries = re.findall(r"(?m)^Summary: (\S.*)$", message)
    if len(kinds) != 1 or len(summaries) != 1:
        raise VersionPolicyError("VERSION_TAG_METADATA_MISSING")
    return kinds[0], message


def _require_advance(repo: Path, previous: str, head: str) -> None:
    start = _tag_commit(repo, previous)
    if start == head:
        raise VersionPolicyError("VERSION_EMPTY_RELEASE")
    # No merge base (unrelated history) is also a failed ancestry check.
    try:
        common = _git(repo, "merge-base", start, head)
    except VersionPolicyError as exc:
        if isinstance(exc.__cause__, subprocess.CalledProcessError) and exc.__cause__.returncode == 1:
            raise VersionPolicyError("VERSION_TAG_PREDECESSOR_NOT_ANCESTOR") from exc
        raise
    if common != start:
        raise VersionPolicyError("VERSION_TAG_PREDECESSOR_NOT_ANCESTOR")


def _verify_new_series(repo: Path, tags: list[str], minor: int) -> None:
    # Historical series are grandfathered, including the published v0.2.0 jump.
    by_minor: dict[int, list[str]] = {}
    for tag in tags:
        by_minor.setdefault(int(tag.split(".")[1]), []).append(tag)
    new_minors = sorted(n for n in by_minor if _LAST_LEGACY_MINOR < n <= minor)
    for current, expected in enumerate(new_minors, start=_LAST_LEGACY_MINOR + 1):
        if expected != current or (prior := by_minor.get(current - 1)) is None:
            raise VersionPolicyError("VERSION_SERIES_NOT_NEXT")
        series = by_minor[current]
        if any(tag != f"v0.{current}.{patch}" for patch, tag in enumerate(series)):
            raise VersionPolicyError("VERSION_TAG_SEQUENCE_GAP")
        opening = series[0]
        kind, message = _metadata(repo, opening)
        if kind != "major":
            raise VersionPolicyError("VERSION_SERIES_REQUIRES_MAJOR")
        bases = re.findall(r"(?m)^Series-Base: (\S+)$", message)
        if len(bases) != 1:
            raise VersionPolicyError("VERSION_SERIES_BASE_MISSING")
        # Bind to the latest previous-series release that preceded this opening.
        if bases[0] != prior[-1]:
            raise VersionPolicyError("VERSION_SERIES_BASE_MISMATCH")
        _require_advance(repo, prior[-1], _tag_commit(repo, opening))


@dataclass(frozen=True)
class VersionEligibility:
    previous_tag: str
    next_tag: str
    small_commits: int
    major_allowed: bool

    @property
    def next_series_tag(self) -> str:
        minor = int(self.previous_tag.split(".")[1])
        return f"v0.{minor + 1}.0"


def eligibility(repo: Path) -> VersionEligibility:
    tags = _tags(repo)
    if not tags:
        raise VersionPolicyError("VERSION_BASE_TAG_MISSING")
    last = tags[-1]
    series, patch = last.rsplit(".", 1)
    next_tag = f"{series}.{int(patch) + 1}"
    count = int(_git(repo, "rev-list", "--first-parent", "--no-merges", "--count", f"{last}..HEAD"))
    return VersionEligibility(last, next_tag, count, True)


def _is_public_edition(repo: Path) -> bool:
    channel_file = Path(repo) / "config/update-channel.json"
    if not channel_file.is_file():
        return False
    try:
        import json
        data = json.loads(channel_file.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("edition") == "public"
    except (OSError, ValueError):
        return False


def assert_release_tag(repo: Path) -> str:
    """Fail closed unless HEAD has the latest sequential annotated release tag."""
    tags = _tags(repo)
    if not tags:
        raise VersionPolicyError("VERSION_TAG_MISSING")
    tag = tags[-1]
    head = _git(repo, "rev-parse", "HEAD")
    if _tag_commit(repo, tag) != head:
        raise VersionPolicyError("VERSION_HEAD_NOT_TAGGED")
    if _is_public_edition(repo):
        _metadata(repo, tag)
        if len(tags) > 1:
            _require_advance(repo, tags[-2], head)
        return tag
    _, minor, version = map(int, tag[1:].split("."))
    baseline = 1 if minor == 0 else 0
    previous = f"v0.{minor}.{version - 1}"
    if version > baseline and previous not in tags:
        raise VersionPolicyError("VERSION_TAG_SEQUENCE_GAP")
    if minor > _LAST_LEGACY_MINOR:
        _verify_new_series(repo, tags, minor)
        if version > 0:
            _require_advance(repo, previous, head)
        else:
            return tag  # Opening metadata was validated above.
    if minor > 0 or version >= 4:
        kind, _ = _metadata(repo, tag)
        if kind == "small":
            count = int(_git(repo, "rev-list", "--first-parent", "--no-merges",
                             "--count", f"{previous}..{tag}"))
            if count < 3:
                raise VersionPolicyError("VERSION_SMALL_COMMIT_THRESHOLD")
    else:
        _tag_message(repo, tag)
    return tag


def release_tag_or_empty(repo: Path) -> str:
    """Development manifest may be built before tagging; deploy never may."""
    try:
        return assert_release_tag(repo)
    except VersionPolicyError:
        return ""


def validate_new_tag(repo: Path, *, kind: str, summary: str,
                     open_series: str | None = None) -> VersionEligibility:
    """Called only by explicit owner-authorized release tagging."""
    if kind not in ("major", "small") or not summary.strip() or len(summary.splitlines()) != 1:
        raise VersionPolicyError("VERSION_RELEASE_REASON_REQUIRED")
    tags = _tags(repo)
    head = _git(repo, "rev-parse", "HEAD")
    if any(_tag_commit(repo, tag) == head for tag in tags):
        raise VersionPolicyError("VERSION_HEAD_ALREADY_TAGGED")
    result = eligibility(repo)
    minor = int(result.previous_tag.split(".")[1])
    if minor > _LAST_LEGACY_MINOR:
        _verify_new_series(repo, tags, minor)
    if open_series is not None:
        if kind != "major":
            raise VersionPolicyError("VERSION_SERIES_REQUIRES_MAJOR")
        if minor < _LAST_LEGACY_MINOR or open_series != result.next_series_tag:
            raise VersionPolicyError("VERSION_SERIES_NOT_NEXT")
        result = replace(result, next_tag=open_series)
    if open_series is not None or minor > _LAST_LEGACY_MINOR:
        _require_advance(repo, result.previous_tag, head)
    if result.small_commits < 1:
        raise VersionPolicyError("VERSION_EMPTY_RELEASE")
    if kind == "small" and result.small_commits < 3:
        raise VersionPolicyError("VERSION_SMALL_COMMIT_THRESHOLD")
    if _git(repo, "status", "--porcelain"):
        raise VersionPolicyError("VERSION_DIRTY_SOURCE")
    return result
