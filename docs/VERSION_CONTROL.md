# Version and release identity

Classification: CANONICAL CONTRACT. An annotated product Git tag, source metadata, build fingerprint, published artifact and active served release are separate identities. Never infer deployment from a tag or source version.

- Read actual metadata: [pyproject.toml](../pyproject.toml), [release_manifest.json](../release_manifest.json), [owner_manifest.json](../owner_manifest.json), [package.json](../dashboard/ui/package.json), package-lock and `forex_ai.__version__`. All must agree at release acceptance according to the existing verifier.
- Inspect [version_control.py](../scripts/version_control.py) for the current `next_tag` (patch) and `next_series_tag` (minor-series opening). [tag_release.py](../scripts/tag_release.py) requires a clean synchronized `main` and matching source metadata. Never rewrite a published tag or publish implicitly.

## Opening a minor series

- Default: increment the latest patch by one. `--kind major` alone still selects a patch; `major` is a change classification, not a SemVer major bump. A `small` patch requires at least three first-parent non-merge commits.
- With explicit Owner approval, select `--kind major --open-series <next_series_tag>` and supply a one-line `--summary`. The rule applies to new series after the historical `v0.2` line: from `v0.N.x` only `v0.(N+1).0` is permitted. No skipped series, nonzero opening patch, or opening without new release commits.
- The opening tag is annotated with `Change-Type: major`, `Summary: ...`, and `Series-Base: <latest preceding-series tag>`; the predecessor must be a strict ancestor. Later patches follow the same series sequentially. Once a new series opens, releases from its predecessor series do not continue under this single release lane. Existing `v0.0`–`v0.2` tags retain their historical acceptance rules.
- [CI/CD](CI_CD.md) owns build/publication; [Update Runbook](UPDATE_RUNBOOK.md) owns verified cutover/rollback. Actual Git refs and sealed artifact/runtime evidence decide identity, not prose. Never run mutating release commands without approval.
