# Deployment review and compatibility boundaries

Classification: SOURCE COMPATIBILITY GUIDE. Original-baseline observations here do not establish the current runtime. For the current tag -> CI -> verified-artifact -> idempotent update contract, **all agents must also read** [CI/CD](CI_CD.md) and [Update runbook](UPDATE_RUNBOOK.md).

## Strategy Package release boundary (Phase 0 target)

Follow [Strategy Protocol §0.2](STRATEGY_PROTOCOL.md#02-strategy-package-lifecycle-policy--owner-approved-direction-2026-11-25). Seal the reviewed package inventory and independent startup pin index with the release and verify dependency/shared/private trust closure; never import unreviewed files added to a running worker's directory. An update/remove preview must identify affected instances, modes, old/new pins, active/last-good revisions and unresolved exposure. Keep required old version-pinned protective handlers; physical uninstall only after positive drain and no references. Do not silently promote modes, re-enable retired IDs, backfill missing types, close broker positions or reset journal/reservations. Rollback preserves frozen ownership and must not resurrect revoked entry eligibility.

Current source includes scoped schema4, independently reviewed package pins and sealed inventory (derive from [Strategy Catalog](STRATEGY_CATALOG.md)), release manifest/bundle pin-index digest and catalog verification at first schema4 config load. Normal approved release generation supplies hashes, not an in-place reseal. The Owner lifecycle API (not a mounted cockpit catalog) supports Add/Pause/Resume/Remove/Retire through CAS/audit/ACK; DRAINING/RETIRED preserve origins and pins. Upgrade/Uninstall via that API remain preview-only; installed pin upgrade is the separate release path below. Bundled and last-good source templates start SHADOW; they are not installed migration or mode evidence. Ordinary cutover rechecks sealed catalogs, protocol and active/last-good refs under lock before/after marker/drain; retain/add only, changed/missing pins or schema migration require separate accepted migration. Recovery validates predecessor against current references even if successor is damaged. Preserve HWM/cashflow lineage, separate Operating Profiles, valid Owner grants and uncertain reservations; never restore stale last-good/tombstones or reset controls. Custom config paths, dependency/private closure, actual worker financial ACK, live positive broker drain, full installer/rollback/backend/browser acceptance remain open. An installed package upgrade is only an explicit, drain-gated operator opt-in (`FOREX_AI_ACCEPT_PACKAGE_UPGRADE=1`) that forces upgraded instances back to SHADOW; see [Update runbook](UPDATE_RUNBOOK.md). See [Strategy Authority](STRATEGY_AUTHORITY.md) and [Strategy Controls](STRATEGY_CONTROLS.md). **Do not release half-migrated source.** Installation/release/activation require separate Owner authorization.

## Scope and prerequisites

This is a source workflow reference, not permission to install, build, change services, deploy, ARM or call a broker. No such operation was run during documentation reconciliation. First install is the documented `scripts/first_install.py bootstrap` path — see [Installation](INSTALLATION.md). The install/operations remediation (2026-11-12) closed the bootstrap/verify status semantics (PLAT-M06/M07), the Linux dependency lock (PLAT-H01), the MT5 transport/provisioning contract (PLAT-M08), the Windows service manager (PLAT-H02), and the dashboard/Owner IPC path (PLAT-H03) in code with Linux tests; host verification and first-install authorization remain separate from upgrades, and Windows/Linux production acceptance (PLAT-V09/V10) is still open. Distribution `fx-ai` retains `forex_ai`, `FOREX_AI_*` and compatible service/data aliases. Never coinstall competing namespace owners.

The coordinated `scripts/deploy_local.sh` / `scripts/release_bundle.py` workflow assumes provisioned Linux service infrastructure, existing Core/Owner/Monitor/Python aliases, protected configuration, journal and runtime environment. Unit installation and initial provisioning are separate. Source templates use legacy names; verify actual interpreter, dependencies, origins and side effects before any later installation. POSIX runtime design is not Windows production-concurrency acceptance.

## Read-only release-parity audit

In an approved environment compare exact annotated tag/peeled SHA, dirty diff, running process identity, authenticated `GET /api/release`, served frontend integrity/assets, sanitized effective config, worker ACK, journal schema and current alias targets. Source tag, package metadata, old activation and active runtime are different planes. No live version is asserted here. Never copy secrets/raw account/provider endpoints into a report.

## Public checkout and internal evidence

`prepare_release_checkout.py` and `deploy_local.sh` do not require `_private/` or internal control documents. Prepare a published tagged checkout with `PYTHONPATH=src python scripts/prepare_release_checkout.py --repo <repo> --destination <new-directory> --tag <tag>`. Internal research/approval evidence stays outside the product artifact; deployment excludes `_private/` even when it exists in the source workspace. The legacy `private_control_manifest()` helper remains available for internal evidence validation only, not as an activation authority.

Published tag verification, clean/synchronized source, frontend integrity, locked dependencies, effective policy validation, tests, account preflight, cutover fencing and rollback remain required. Absence of private documents does not bypass any of these product safeguards. Service provisioning and operator-supplied configuration/credentials remain prerequisites.

Later approved build/check should use one exact immutable checkout, pinned dependency/asset inputs, frontend build before integrity/render tests, complete backend/frontend collection with explicit skips and a matched bundle manifest. Commands may write environments/last-good state, initialize DB or contact services; do not label `check` or a script name intrinsically side-effect-free.

## Required account binding

Account binding is a mandatory provisioning step before accepting live financial telemetry/Level or using account-bound execution paths. An unbound OBSERVE observer may still collect market/account snapshots; that alone does not establish financial UI readiness. Binding is NOT ARM, does not enable execution, and does not reset V0.

Use the managed runtime Python and exactly the same OS user, HOME, configuration and MT5 connection environment as the service. `FOREX_AI_CONFIG_DIR` alone does not relocate the binding: its default path is `$HOME/.config/forex-ai/account_fingerprint`. For isolated testbeds, use their isolated HOME; never accidentally bind the operator's unrelated default environment.

From the provisioned source root, with that environment already selected:

```bash
# Preview only. Check login/server/currency against the intended MT5 account.
"$RUNTIME_PYTHON" scripts/bind_account.py

# Copy the exact fingerprint from the reviewed preview; do not recompute it
# from the current account automatically at confirmation time.
"$RUNTIME_PYTHON" scripts/bind_account.py --confirm \
  --expected-fingerprint '<reviewed-64-character-fingerprint>'
```

`RUNTIME_PYTHON` is the absolute managed venv interpreter path selected by the installation, not system Python. In a source-only checkout, set `PYTHONPATH` to its absolute `src` directory as required by the runtime. The preview contains account identifiers: review locally, do not publish it in logs or support tickets. This CLI belongs to the source tools; a wheel-only installation must provision it separately.

Confirmation without an expected fingerprint is rejected. A fresh account read whose fingerprint differs returns `account_changed` (exit 4), without writing. Invalid arguments return exit 2. Do not retry with a new fingerprint until the operator has reviewed the new identity. Successful confirmation writes only the account fingerprint; a deliberate account change requires a new reviewed preview/confirmation. Services must never auto-rebind on restart.

After binding, re-read the binding in the service context and verify `/api/status`: account bound, financial state LIVE, audited V0 and Level consistent with the journal. Restart only the scoped dashboard if its context changed and recheck. An initialized baseline uses the first persisted positive native account equity (USD and USC are not interchangeable), while later ordinary snapshots/restarts must not rebase it. Explicit reset/funding behavior has a separate lifecycle. Keep OBSERVE, execution disabled and DISARM/KILL during provisioning acceptance; binding does not establish scanner/executor readiness or permission to trade.

## Activate and verify

Only after separate Owner release approval and independent review: use the coordinated sealed bundle, exclusive release lock and persistent entry fence, drain applicable workers, and refuse cutover with SEND_STARTED/UNKNOWN. Preserve account binding, operator state, existing configs/timer enablement and journal. Read back exact served process/assets/config/schema and worker identities before declaring activation. A source test or successful command is not runtime parity.

Current source rejects missing bundle identity for ARM and versioned strategy/config writes; authenticated emergency DISARM/KILL remain available. This source contract does not prove that the target host is running the corrected bundle.

The MT5 bridge UI password (`mt5_ui_password` under the runtime config dir)
is operator-supplied on the host and is never stored in the repo, a tag, a
wheel or a release bundle; after a redeploy or reinstall, set it fresh on the
host before using the bridge UI. No password value is recorded in this guide.

## Recover or roll back the whole bundle

Same-schema rollback retains the live journal and requires a verifiable previous FE/BE/config/venv bundle. Release errors `RELEASE_FENCED_ROLLBACK_FAILED` / `RELEASE_RECOVERY_REQUIRED` retain the entry fence; inspect and reconcile, never bypass the guard.

Original A uses schema16 and rejects17. `RELEASE_SCHEMA_ROLLBACK_COMPATIBILITY_REQUIRED` blocks a release when current/previous schema compatibility is not established. Additive DDL is not a down migration. A copied backup, changed manifest integer or restored symlink is not safe cross-schema recovery. Snapshot restore must not discard later intent/deal/external events: require proven quiescence and separately approved recovery, otherwise reconcile and roll forward under fence.


## Optional drop-ins and retired research units

The installer renders the two observation overrides and scanner/executor daemon template into `optional-units/<unit>.service.d/50-reviewed.conf`. These files are reviewed artifacts, not automatically installed overrides. Selecting a daemon instead of a timer-driven worker requires a separate service change and confirmation of serial invocation, shared runtime-socket paths, shutdown/drain and worker ACK behavior.

`forex-ai-kronos.service` has been removed from the repository (`deploy/`). Legacy `release_bundle.py` continues to ignore that unit name if still present on an older host until explicitly decommissioned on the target host.

Use [Runtime policy contract](RUNTIME_POLICY_CONTRACT.md) for separate reduce-only permission, unresolved-send recovery boundaries, UTC calendar semantics, authoritative dependency locks and the distinction between source verification and target-host acceptance.

## Package authority at release

Apply the unified [Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md): exact reviewed pin and scope, Owner-selected mode and current worker ACK. The separate certificate catalog, expiry and Telegram alerts are retired; historical receipts remain audit evidence. Validate both bundles before cutover or rollback. This guide does not authorize deployment.
