# Versioning Reference

**Classification:** Guide.
**Canonical Authorities:** [Version and Release Identity](VERSION_CONTROL.md) · [CI/CD](CI_CD.md).

---

## Release Identity Policy

- **Format:** Annotated Git tags following Semantic Versioning (`v0.<minor>.<patch>`), validated by `scripts/ci_release.py check-tag`.
- **Tag Metadata:** Every annotated release tag declares `Change-Type: major` or `Change-Type: small` (where `small` requires at least 3 non-merge commits since the previous tag).
- **Synchronized Identity Files (6 files):** `scripts/check_docs_ssot.py` and release CI enforce exact version parity across:
  1. `pyproject.toml`
  2. `src/forex_ai/__init__.py`
  3. `dashboard/ui/package.json`
  4. `dashboard/ui/package-lock.json`
  5. `owner_manifest.json`
  6. `release_manifest.json`

No current or next release number is hardcoded here. See [Historical Status](../STATUS.md) for dated baseline records.
