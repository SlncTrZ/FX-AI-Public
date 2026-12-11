"""Public deployment must not require or distribute internal research docs."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_does_not_require_or_package_private_authorities():
    script = (ROOT / "scripts/deploy_local.sh").read_text()
    assert "private_control_manifest" not in script
    assert "PRIVATE_CONTROL_DIR" not in script
    assert '--exclude \'_private/\'' in script
    # Preserve independent production safeguards.
    for guard in ("assert_release_tag", "assert_synced_with_upstream",
                  "release_account_preflight.py", "--require-hashes",
                  "build-integrity.json", "Runtime policy inputs verified"):
        assert guard in script
