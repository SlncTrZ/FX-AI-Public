# FX-AI CI/CD: verified releases and guarded production updates

**Agent/operator handoff:** Read [UPDATE_RUNBOOK.md](UPDATE_RUNBOOK.md) for idempotent update decisions, required approvals and recovery boundaries.

## Strategy Package release pin index (Phase 0 staging)

The reviewed release allowlist is `deploy/strategy-package-pins.json`, schema 1, relative `INSTRUMENT/TF_Name` → manifest SHA-256. Package files live under `deploy/strategies/`; existing tracked-source archive and installer copy the deploy tree. Do not generate approvals by scanning packages. `scripts/release_manifest.py` calls the release library to verify the declared packages as data and record the index SHA-256 in the generated release manifest; `ci_release.py` checks the digest on pack and archive verification; `release_bundle.py` verifies the same index and seals it with existing artifact hashes. Never reseal a modified complete bundle. Legacy releases without a package tree/index continue to verify without this optional field.

The process loads reviewed verified bytes once at first schema4 configuration load from the actual sealed release source root. No operator-supplied module paths, runtime import from dropped folders, or automatic TRADE. The existing lock/installer and release trust boundary remain authoritative; full installed dependency/private LAB closure and protected migration/rollback acceptance are not yet complete. Current source pin inventory is derived from the index and [Strategy Catalog](STRATEGY_CATALOG.md). Phase 0 migration/recovery and RET-01 remain release-acceptance blockers; do not publish/activate a half-migrated source.

The optional manifest-inventoried `evidence/shared_dependencies.json` pins named release-relative Python source and/or Linux lock bytes. Validate before code import and at seal/verify; the installer retains lock files without overwriting differing content. This does not certify installed distributions or unlisted imports. BTCUSD/M15 and LAB pins establish reviewed byte integrity only; not economic qualification, financial conformance or deployment readiness.

Package-aware ordinary cutover requires the sealed `deploy/strategy-package-runtime.json` protocol (schema4/lifecycle1/ACK2) and exact retained package pins in both release roots. `scripts/release_bundle.py` invokes inert compatibility checks before the maintenance marker and after drain; recovery validates the predecessor against current active and last-good references. No normal cutover may silently replace/remove a pin or perform the first schema migration. Explicit version migration, positive drain, archive/uninstall, custom config-path and full recovery/installer acceptance remain open.

## Current scope

The GitHub workflows in `.github/workflows/` automate validation, release
construction, publishing, and **opt-in** production activation. The workflow
configuration alone does **not** register a runner, configure GitHub protection
rules, deploy software, or authorize live trading.

- `ci.yml` (main, pull requests and manual runs): Linux runs the full backend
  suite and builds the wheel. Windows runs the same regression collection in
  three parallel groups on the exact Windows lock. All three must pass; a
  single green group does not establish Windows coverage. The frozen XAUUSD
  H1/M30 replay runs on Linux and on the first Windows group. UI and Owner
  browser checks run separately against real Chromium. No production secrets.
- `release.yml` (annotated release tags): publication has its own checks,
  including a full, **unsharded** Windows regression. A green `ci.yml` run
  does not replace tag validation or the release workflow. Successful publish
  produces the wheel and stamped UI in a verified archive with SHA-256 and a
  per-file manifest on GitHub; it does not prove a production cutover.
- `release.yml:deploy`: only if repository Actions variable
  `FX_AI_AUTODEPLOY` is **exactly** `true`. Uses an appropriately protected
  `fx-ai-production` GitHub Environment, a dedicated `fx-ai-deploy` runner,
  archive verification, separate detached Git worktree, and the existing
  `deploy_local.sh check` / `deploy_local.sh update` / `release_bundle.py`
  cutover and recovery contract. No new parallel installer.

## One-time GitHub and production setup (not performed by these workflows)

1. Restrict creation/updates of tags matching `v0.*.*` to authorized release
   maintainers using a GitHub repository ruleset. The workflow discovers tags
   with that pattern; the release verifier rejects invalid formats and sequences.
   Protect `main` and require a green `FX-AI CI` run for merges.
2. Create Environment `fx-ai-production`; restrict deployment refs to the
   approved release tags and configure approval/protection rules supported by
   the repository plan. **If independent approval is not available for this
   private repository, keep automated production deployment disabled** until
   a supported independent approval mechanism exists.
3. Provision an isolated, dedicated Linux x86-64 self-hosted Actions runner
   with labels `self-hosted`, `linux`, `x64`, `fx-ai-deploy` **under the
   already-authorized production operator account**. The existing
   `deploy_local.sh` operates on that runner's local service runtime,
   config, journal, symlinks, and user-systemd; the runner must be on the
   provisioned target. Do not grant this runner PR jobs, use it as a generic
   shared runner, or put credentials in the repository. Keep the runner and
   Actions runtime patched and restrict network/OS permissions.
4. Check the provisioned runtime aliases, managed venv, `systemctl --user`,
   effective account binding, rollback prerequisites and same-schema
   compatibility. A first install is a separate, explicitly authorized
   operation using `scripts/first_install.py bootstrap`; CI deploy **only
   upgrades an already provisioned installation**.
5. Only after the above: create repository Actions variable
   `FX_AI_AUTODEPLOY=true`. Leave it unset or `false` for build/publish-only.

No runtime passwords, broker credentials, news ingest keys or SSH keys are
required by the release build. `NEWS_INGEST_API_KEY` is a host-provisioned
runtime value for the Owner gateway: it is never read from source, embedded in
the wheel, UI bundle, archive or release manifest, and an artifact containing it
must be rejected. `telethon` stays in the locked dependencies only for the
Telegram **alert notifier** user session; the news ingest path must not import it
or require a session, and the dependency-integrity test enforces that
separation. Keep runtime credentials within the provisioned host account; never
print or upload them in workflow logs or artifacts.

## Version identity: mandatory before creating the NEXT tag

[Version Control](VERSION_CONTROL.md) is the canonical version/tag contract. Read actual source metadata and tag policy at review time; no hardcoded next version. CI verifies exact annotated tag/source/metadata/wheel/UI identity. No tag rewrite or publishing without explicit approval.

[Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md) requires reviewed pin/scope verification through cutover and rollback; preserve historical journal evidence. A passing seal or CI run is not installed worker or broker acceptance. The structural documentation gate checks the SSOT map and source metadata; it is not proof of semantic or runtime acceptance.

## Production safeguards and operational recovery

The deployment job downloads **only** the artifact produced by its own
successful workflow run. Before any runtime operation, it checks the tarball
SHA-256, path safety, every packaged file hash, wheel SHA-256/version, Git SHA,
release manifest and UI source/build fingerprint. It creates an isolated
worktree for the exact tag without modifying the operator's development tree.

`deploy_local.sh check` validates the source, pinned locked dependencies,
packaged UI, source/version metadata, and full tests; `deploy` also verifies
the bound account before staging. It installs the already-tested CI wheel
instead of rebuilding a different wheel from production source. Its existing
exclusive release lock, entry fence, worker-drain, backup, immutable staging
and multi-component cutover/rollback continue to own activation.

A failed test, missing dependency hash, mismatched release identity, stale UI,
unreconciled order intent or incompatible journal schema must **fail closed**
without activating the new release. Activation-time errors use the existing
rollback/recovery mechanism; failures before activation leave the currently
active release intact but may require cleanup of incomplete staging data.

**No automatic ARM / execution enablement / broker order is added.** Existing
operator control state is not reset just to complete an update. A cross-schema
rollback is not assumed safe; reconcile/roll forward under the existing fence
instead of restoring an old database blindly.

On the provisioned target, the existing manual recovery commands remain:

```bash
bash scripts/deploy_local.sh status
# Only with explicit operator authorization:
# bash scripts/deploy_local.sh rollback
# bash scripts/deploy_local.sh resume
```

## Failure diagnostics

- `CI_RELEASE_PACKAGE_VERSION_MISMATCH`: align metadata in a **new** commit,
  then create a **new** tag; do not force-move the old one.
- `CI_RELEASE_UI_SOURCE_MISMATCH`: the downloaded UI build does not correspond
  to the exact source. Rebuild CI; do not patch production assets manually.
- `RELEASE_WHEEL_HASH_MISMATCH`: reject artifact; inspect download integrity.
- `VERSION_TAG_*`: check tag sequencing, annotation and published tag commit.
- `RELEASE_SCHEMA_ROLLBACK_COMPATIBILITY_REQUIRED`: block cutover, verify
  schema and recovery policy; never bypass it.
- Missing `fx-ai-deploy` runner / environment approval: artifact is still
  published but production deployment is **not** considered complete.
- Existing GitHub Release: publishing fails instead of replacing artifacts;
  investigate the prior release and do not overwrite immutable assets.

Local verification: `python -m pytest tests/test_ci_release.py -q`,
`bash -n scripts/deploy_local.sh`, plus full backend/frontend test suites.
The first real production CI run and runtime post-cutover probes require a
separately observed workflow and host-level verification.

### Local Windows sandbox regression

Use the Python 3.12 verification venv provisioned from
`requirements-windows-sandbox.lock`, a disposable checkout, and isolated
HOME/config/data/temp with no broker or provider credentials. From the repo root:

```powershell
& $SandboxPython -B -m pytest tests deploy/strategies -q -p no:cacheprovider --tb=short -o faulthandler_timeout=120
```

`$SandboxPython` is the full path to that sandbox's `python.exe`. `-B`
prevents Python imports from creating `__pycache__` in the reviewed package
fixtures; no-cacheprovider avoids the pytest cache. The 120-second setting
prints stack traces when a test stalls and does **not** terminate it. Run
under a supervisor with a **45-minute hard deadline** (matching the Windows
CI job); on timeout terminate only the sandbox process tree and mark the
run incomplete. A skipped test is not a pass, and this does not verify a
production install.

## Capital and Owner-control regression boundary

Release checks must cover one effective policy across scanner, reservation and final dispatch; same-lot atomic fresh reallocation and account-scope/UNKNOWN contention; persistent cashflow-adjusted HWM; exact certificate provenance; initial SHADOW; mandatory HTTP config ACK and rollback; financial fingerprint ACK, unavailable projections and all instance/fund/adapters as applicable. See [Strategy Authority](STRATEGY_AUTHORITY.md), [Runtime Policy](RUNTIME_POLICY_CONTRACT.md), [Strategy Controls](STRATEGY_CONTROLS.md) and [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md). Focused isolated tests and TypeScript noEmit do not replace full locked backend/UI build/browser/installer/recovery and actual worker acceptance. Preserve historical test receipts separately; no deploy/tag authorization follows.
