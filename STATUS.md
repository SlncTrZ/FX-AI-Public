# FX-AI status

Classification: HISTORICAL VERIFICATION RECORD — NOT CURRENT HEAD OR PRODUCTION ACCEPTANCE. Source identities and test results below belong to dated historical snapshots. Current [Strategy Authority](docs/STRATEGY_AUTHORITY.md) assigns Owner-controlled FX-AI financial management to all strategies; strategy owns Alpha, original preset and geometry. Historical findings/receipts do not override this policy or authorize deployment.

## Production deployment record — 2026-11-18

This section records an operator-authorized install of the published `v0.2.4`
release on the Linux production host. It is a deployment receipt, not a test
verification, and it does not change the release decision below.

- Artifact installed: `fx-ai-v0.2.4-c288cbe4d8b6.tar.gz`, SHA-256
  `34095fc2043a041523c6176ed59bbad1761018e3dcd7e9f60f88dce980bfc19e`,
  matching the published `.sha256` sidecar and the `v0.2.4` GitHub Release.
- Installed release identity: `v0.2.4:c288cbe4d8b62599ec3683d9a657d5f72f83dc04`;
  release tree `~/apps/forex-ai/releases/v0.2.4-20261118T014214Z-c288cbe4d8b6`,
  runtime venv `~/apps/forex-ai/venvs/v0.2.4-20261118T014214Z-c288cbe4d8b6`
  installed from `requirements.lock` with `--require-hashes` plus the bundled
  wheel. The tree was sealed with `scripts/release_bundle.py` (`seal`), so
  `release_bundle.json` carries `release_id`, per-artifact hashes and the
  installed Python package hash.
- Layout: `Core`, `Owner` and `Monitor` aliases plus the managed venv alias
  (`~/.venvs/forex-ai-runtime`) all resolve to that release;
  `scripts/update_policy.py` reports `ALREADY_CURRENT`, so the documented
  `scripts/deploy_local.sh update` path is the future update mechanism.
- Prior state: a legacy flat install whose Python package was an editable
  install pointing at a CIFS mount of a developer workstation, with a stale
  release manifest and stale `release-previous.json`. That layout is gone; no
  production process imports code from the mount any more. Operator chose not
  to retain the replaced tree, so this deployment has no in-place rollback copy.
- Unit files were replaced with the published `v0.2.4` templates; the two
  reviewed `service.d` drop-ins were re-rendered against the managed venv and
  kept their daemon-worker behaviour. The Owner UI root override was corrected
  to the release's `dashboard/ui/dist` path.
- Journal was not recreated or migrated: schema 17 unchanged, control state
  remained `armed=1`, `kill_switch=0`, `maintenance_mode=0` under operator
  reason, with zero open positions and zero uncertain order intents before and
  after cutover. `scripts/ops_health.py` reported `healthy: true`,
  `db_integrity: ok`, `unresolved_execution_intents: 0`; all forex-ai services
  and timers were active afterwards.
- Not performed for this deployment: a fresh full test-suite run on the host,
  a rollback drill, and any broker-forward order. Known open item on the host:
  the optional five-minute H1-Vision worker fails closed with
  `VISION_NOT_CONFIGURED` because the operator configuration defines no vision
  model; that predates this deploy and is unrelated to the release identity.

## Post-deployment read-only verification — 2026-11-18, 09:13 ICT

This verification followed the operator's deploy; it did **not** change
ARM, MT5 state, broker orders, accounts, configuration, systemd units or
the production journal. It supplements the earlier deployment receipt,
not broker-forward/live-strategy acceptance.

- **Release identity:** Core, Owner, Monitor and the legacy `current` alias
  all resolve to `v0.2.4-20261118T014214Z-c288cbe4d8b6`.
  The managed venv alias resolves to its versioned venv. The installed
  `release_bundle.json`, release/owner manifests, Python package version,
  UI build stamp and `ci-artifact.json` agree on
  `v0.2.4:c288cbe4d8b62599ec3683d9a657d5f72f83dc04`.
  Git commit `ceaffdc` is subsequent documentation only, not a new runtime.
- **Services:** `forex-ai-candidate-scan`, `forex-ai-execute-pending`,
  `forex-ai-observe`, `forex-ai-dashboard` and `forex-ai-owner-gateway`
  were `active/running` through the actual systemd user bus.
  `forex-ai-d3-observation` and `forex-ai-missed-quotes` were also
  `active/running`, with valid installed WorkingDirectories.
- **Journal:** read-only `PRAGMA quick_check(1) = ok`, a recent engine
  heartbeat, `reconciled=true` on the latest safety snapshot, and fresh
  D3/missed worker heartbeat rows at approximately 02:13 UTC.
  `order_intents_v1` contained one `REJECTED` intent, not an unresolved send.
- **Outcomes not yet established:** `candidate_decisions=29`;
  `candidate_advisory_v1` had 18 `COMPLETED` / 11 `UNAVAILABLE`,
  while `advisories_v1=0`. All 29 `missed_setups_v1` records were
  `WAITING_ENTRY`; `missed_broker_cursors_v1` tracked one symbol.
  This is worker progress, **not** a validated confidence score or
  proven Shadow win rate.
- **Open:** `forex-ai-h1-vision-5min.service` remains `failed`
  (the deployment receipt above records `VISION_NOT_CONFIGURED`);
  real account-bound broker `trade_tick_size`, `order_check` and fills,
  a fresh full host regression, three-month LAB observation and a tested
  production rollback path remain unverified. There is only one local
  release tree and no `release-previous.json`.

**Disposition:** `v0.2.4` is **PUBLISHED / INSTALLED / CORE + WORKER HEALTH
OBSERVED**. Live broker and strategy-outcome acceptance is separate.

**Addendum 2026-11-18 (evening):** the `current` alias resolved to the `v0.2.9` release tree (`v0.2.9:44334b78b557c402ebcf1ea7095708c0bf42f9c3`) when this review started; the `v0.2.10` deployment finished during the review and `current` now resolves to `v0.2.10:963e6eaf3f3f7e13b63a83bb006886cbb34de49e` (verified from its `release_bundle.json`). The v0.2.4 receipt above remains the record of that install, not of the currently served release.

## Historical source verification — 2026-11-16

This section records the dated v0.2.0 verification, not later source HEADs.
Tag `v0.2.0` was moved on 2026-11-17 and now points at `bf3c8d0ad802ddf0191f710cb3bd665f8b3c2b6b`; the resolve-everything commit `1c0006f30000f9db566c60c950674d966182682a` is no longer tagged `v0.2.0`. The 2026-11-17 audit baseline
was the later commit `80e9abd1093ddfc923c343022fed91cd720796bb`.
The dated sections below are historical verification records; do not
substitute their counts for fresh tests of later source changes.

- The 2026-11-16 resolve-everything snapshot on `main`, tagged
  `v0.2.0`, recorded: `strategy/v1/` and `strategy/v2/`
  deleted, mode ACK verification added, pytest summary fixed, UI suite
  green. Git history was rewritten once to purge the old MT5 bridge
  password literal (all commit hashes before this HEAD changed).
- Full backend suite at this HEAD: **2,352 passed, 2 skipped, 0 failed**
  (final integration run 2026-11-16, 325.90s). The pytest summary line
  prints again: the earlier "process dies at sessionfinish" was a `-qq`
  misdiagnosis (CLI `-q` + `addopts = "-q"`); `addopts` removed.
- V3 cutover complete: strategy sizing authority (HIGH 1) and V3
  production path (HIGH 2) closed; LAB importer verified functionally;
  independent re-audit verdict ~90% of advertised behavior (was 80–85%).
  ATR justification backed by a real v3-vs-v2 parity test (10 plugins by
  signal-authority tests, 6 by `test_v3_matches_v2_for_remaining_plugins`);
  parity proof survives the v1/v2 deletion as SHA-256-verified golden
  snapshots in `tests/fixtures/v2_golden/`.
- Remaining known items at this HEAD: `_private/` frozen manifests still
  pin v2 sources (tick replay fails closed on them until regenerated);
  the MT5 bridge UI password must be set fresh at redeploy (no live
  bridge exists now; the old literal is purged from git history);
  the CCI/ichimoku 1s dispatch-receipt race margin is unchanged.
- At that date nothing was deployed; no runtime existed on the host (later
  superseded by the 2026-11-18 deployment record above). Deploying and any
  trading activation remain explicit owner decisions. The release decision
  below (UNATTENDED LIVE NOT APPROVED) still stands.

## Source and release identity

The active release series is `v0.2.x` (tags `v0.2.0`–`v0.2.10`; HEAD `963e6ea`, `chore(release): prepare v0.2.10 shadow replay fix`, at the time of this update). The `v0.0.x` / `6f5a9ad` (`v0.0.15` baseline) line below is superseded history from the 2026-11-12 verification. No new tag, deployment or trading activation is implied by these results. Legacy `v0.1.x` notes describe a different historical lineage.

The tested executable/test/config/build inputs, including new untracked code and retired inputs, have SHA-256 `ad86248d1ca356980c2a8c11058f66145991ce839372c7677215675dfd646525` (678 inputs). The before/after full-suite fingerprints match. Markdown and private evidence are excluded from this code-input identity; Git HEAD alone does not identify the dirty working tree.

## Verification performed on 2026-11-12

| Plane | Result | Scope and limits |
|---|---|---|
| Backend, Linux / Python 3.12.3 | **1,788 passed, 0 failed, 0 errors, 0 skipped** | Full `tests/` rerun 2026-11-13 in a venv built per `requirements.lock` (pandas 3.0.5, numpy 2.5.2, rpyc 6.0.2, pytest 9.1.1). Receipt: `_private/2026-11-13-full-backend-rerun.md`. Supersedes the round-2 run (1,700 passed, 279.94 seconds, 8 process-pool `fork()` deprecation warnings; system Python without pandas/rpyc, and it missed 50 tests in `tests/agent_a`/`tests/agent_b`). |
| Frontend build, previous round | **PASS; not rerun** | Clean `npm ci --ignore-scripts`, TypeScript and Vite. |
| Frontend unit tests, previous round | **71/71 PASS; not rerun** | Node 26.13.0 / npm 11.20.0 in an isolated source snapshot. |
| Chromium browser acceptance, previous round | **PASS; not rerun** | Streaming/ticks, UI configuration, mobile/reduced motion, Viewer/Owner authentication and rejected-control ACK. Test fixtures only. |
| systemd offline verification, previous round | **41 unit/timer files; exit 0; no diagnostics; not rerun** | Rendered source/interpreter paths and isolated runtime directory. No daemon reload or service start. |
| Packaging | **Wheel build/inspection PASS** | `fx_ai-0.0.15-py3-none-any.whl`; new runtime modules present, private state absent. This is an unsealed working-tree artifact. |
| Windows / GitHub Actions jobs | **Not executed for the final patch in this session** | Windows hash-lock CI job added. Earlier Windows counts do not certify the later patch. Local frontend Node version differs from the CI Node 22 job. |
| Broker-forward / production host | **Not performed** | No real MT5 order, cancellation, ARM, cutover or live account mutation. |

## Implemented remediation

The verified code includes bundled and legacy-default H1 gates for SMC/Keylevel, correct portfolio exposure wiring, protected pending exposure, candidate-local reservation mismatch rejection, exact release fencing, per-instance execution permission and account-scoped reservation lookup.

Expired pending orders now use the durable CANCEL lifecycle with final account/ownership checks, persisted unknown outcomes and positive broker readback before risk release. Entry permission is separate from an explicit reduce-only opt-in, which remains disabled by default.

Canonical instrument identity flows from account-scoped broker mapping through eligibility, symbol risk, portfolio normalization and reservations. Special strategies use reviewed capability descriptors and typed context adapters. This supports the currently declared families, not arbitrary atomic multi-leg plugins.

Grid baskets freeze configuration identity, quota and loss fraction per account/symbol/instance. Provisional admission compensation refuses active or unknown dispatch evidence. Expired no-dispatch crash gaps are recovered through the actual reconciler path; a bare TTL never frees uncertain broker exposure.

Strategy configuration changes have a durable crash barrier spanning YAML and SQLite audit. Loader refusal and explicit hash/audit recovery replace any claim that filesystem rename and SQLite commit form one transaction. Owner UI save, worker ACK and effective trading authority remain distinct.

Installer paths, environment seeds, unit backups, staged trees and versioned virtualenv creation have regression coverage. Dependency locks remain platform-specific and hash-checked. Stale unused lock/UI artifacts were retired from the product surface without rewriting Git history.

## Round-two continuation

The actual `execute_pending` request builder is covered for tick-grid geometry collapse, missing capabilities and rejected initial preflight. Proven-unsent work is compensated under the shared dispatch lock and one SQLite transaction. Stored SEND_STARTED/UNKNOWN/ACCEPTED state or another worker/account's claim cannot be overwritten by a stale rejection. F23 is source-verified.

Production guarded ENTRY now invokes the durable lifecycle send primitive, records its mutation and immutable original R before the network call, and updates readback evidence. It uses the existing canonical risk reservation without adding a second budget row. ENTRY, CANCEL, CLOSE and recovery share their default dispatch lock. F17 remains partial because legacy risk and close-operation representations have not all been migrated away.

Cutover validates all targets before switching, requires the persisted recovery fence, syncs alias-parent directories and checks MainPID/ActiveState after stop. Real child-process exits after each of four alias renames recover the complete bundle in tests. Systemd is a test double in these drills; production cgroup/process-topology acceptance remains open.

The final full suite includes 39 new cases. An earlier run was 1,689 pass / 2 fail: the synthetic gold fixture incorrectly held a EURUSD reservation, and a two-worker ACK timing check measured 3.002584 seconds against a 3-second limit. The fixture now uses real matching admission records; the timing threshold was not weakened. A later full run still measured 3.079488 seconds, so the reload path was profiled instead of weakening the limit. Repeated YAML parsing dominated the profile. The loader now explicitly selects CSafeLoader when available and falls back to SafeLoader, reads current bytes every time, and has eight safety/reload/fallback regressions. The focused two-worker ACK measured 2.4231 seconds after the parser change, but a subsequent full run still measured 3.068469 seconds. A deterministic scheduler regression then removed a redundant 100 ms idle poll for already-ready work without overlapping children; the focused rerun measured 2.8362 seconds. All failed logs are retained, and timing varies with workload. This is not a universal latency SLA. The 2026-11-13 venv rerun passed the two-worker ACK test, both in the full run and in a single rerun. A system-Python run the same morning failed the same test at 3.239 seconds while a pip install ran concurrently on the host; the threshold was not weakened.

The unchanged frontend has 84 verified source inputs; previous build/E2E results are historical, not repeated round-two runs. The 70-code register is now **47 CODE_VERIFIED, 14 CORRECTED_POLICY, 9 open/partial**. A metadata-only inventory covers 380 tracked research/evidence files; none were moved or deleted.

## Remaining acceptance boundaries

Not all audit findings are closed. Same-UID backend trust and target Owner provisioning, stricter worker filesystem/capability isolation, production-host multi-alias cutover acceptance, complete legacy ENTRY/risk/close-operation representation migration, generic multi-leg strategy support and historical research/log publication policy remain open or partially addressed.

See [Runtime policy contract](docs/RUNTIME_POLICY_CONTRACT.md), [Strategy controls](docs/STRATEGY_CONTROLS.md), [Deployment guide](docs/DEPLOYMENT_GUIDE.md) and [Owner/Viewer boundary](docs/OWNER_TUNNEL.md).

**Release decision: SOURCE REGRESSION VERIFIED WITH EXPLICIT OPEN ITEMS — UNATTENDED LIVE NOT APPROVED.** Default templates remain OBSERVE and execution disabled, with fresh journals DISARM/KILL. Tests do not authorize deployment or activation.
