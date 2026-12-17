# FX-AI update runbook — contract for operators and agents

**Scope:** A verified *upgrade of an existing installation*. This document is
tracked with the source and must be read alongside [CI/CD](CI_CD.md),
[deployment recovery](DEPLOYMENT_GUIDE.md) and
[version policy](VERSION_CONTROL.md) before modifying release code.
It is not permission to deploy, change broker settings, or ARM trading.

## Strategy Package update gate (Phase 0 staging)

Apply the unified [Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md): reviewed pin and exact package scope. Preserve historical journal receipts, but do not look for a separate certificate catalog, expiry or Telegram gate; those are retired.

For a package-bearing release, verify the independently reviewed `deploy/strategy-package-pins.json` digest in the generated manifest, CI archive and sealed bundle, and all declared package/source bytes. Never generate a pin from unreviewed dropped files, bypass a mismatch, edit a published release in place or reseal a damaged bundle. Compare exact old/new package and instance lineage, preview active/last-good migration and unresolved exposure, preserve old reduce-only/reconciliation handlers, and require the actual catalog-bound worker ACK. Rollback must not revive retired/revoked entry eligibility. Current source schema4 loader/catalog and logical lifecycle are partially implemented; bundled and last-good templates are scoped SHADOW. Installed package upgrade exists only as an explicit, drain-gated operator opt-in (`FOREX_AI_ACCEPT_PACKAGE_UPGRADE=1`, see below); offline archive staging/rollback/crash recovery is available as a hash-guarded transaction helper (see below), while real-host archive/physical uninstall and full installer/recovery acceptance remain open. Preserve valid Owner grants/modes; upgraded or first-applied instances start SHADOW under Runtime Policy, never mass reset or infer activation.

The package-aware cutover preflight requires sealed runtime protocol and exact prior pin retention, including inactive origins, retired tombstones and last-good references. Normal forward activation may only add reviewed pins; missing/changed old pins or first schema migration are blocked before service/alias changes. Recheck after durable maintenance marker and drain; lifecycle mutations recheck the marker inside the config lock. Failed activation recovery validates the predecessor against current config refs without trusting the failed successor. Never restore config bytes automatically or treat catalog compatibility as a broker drain receipt. Custom runtime strategy paths and actual versioned migration/archive/uninstall on a real host require separate acceptance (the offline durable transaction helper below is only the code-level staging/rollback layer).

### Installed package upgrade (explicit operator opt-in)

A release whose reviewed package bytes changed for a package that is already installed cannot use the ordinary preserve-and-add-only cutover. It needs the explicit installed-upgrade path, and is **never** implicit:

- Set `FOREX_AI_ACCEPT_PACKAGE_UPGRADE=1` on the operator shell that runs `deploy_local.sh update`. Without it the cutover fails closed with `PACKAGE_TRANSITION_ARCHIVE_OR_UPGRADE_REQUIRED`.
- Every changed installed package must have an old → new pin entry; the release bundle derives it from the two sealed catalogs. Same instrument and decision timeframe is enforced.
- A **positive drain** is mandatory: zero nonterminal/UNKNOWN intents, unresolved claims, active reservations, unresolved mutations and open shadow trades for the affected instances, plus a fresh (≤30 s) verified broker capture showing zero positions and zero pending orders. Missing or stale capture is `PACKAGE_TRANSITION_DRAIN_REQUIRED`, not a pass.
- Every affected active and inactive instance returns to `shadow`; Owner re-enables `trade` explicitly after review. Retired pins whose package changed stay blocked.
- The rewrite of `strategy.yaml` and `strategy.last-good.yaml` happens only after the durable cutover fence and drain, is guarded by the strategy control lock and the config transaction barrier, and records `RELEASE_PACKAGE_UPGRADE` in the journal. The exact predecessor bytes are preserved in the cutover record; recovery restores them before validating the predecessor, so an old release is never paired with new pins.
- After an interruption with a package snapshot, use fenced **rollback**, not resume. Under the strategy lock the cutover record binds exact predecessor and successor hashes to a unique transaction revision. Recovery verifies both backups, current bytes and any pending sidecar before writing either file. It removes only matching release-owned barriers after both predecessor files verify. A foreign barrier, altered config, corrupted backup or legacy interrupted write without this proof requires operator review. Never delete a sidecar manually. Verify fresh catalog-bound predecessor worker ACKs separately before enabling entries; byte recovery alone is not an ACK.
- Explicit rollback after a successful pin upgrade requires the matching pair of verified bundles, unchanged active/last-good config hashes and a new positive drain. It rewrites the affected pins/presets to match the predecessor and keeps the affected instances in SHADOW; it does not restore old TRADE modes. If config changed after cutover, the matching receipt is missing, or drain cannot be proven, stop and review; do not force the rollback.

### Offline durable archive staging (operator-only, not activation)

**Mixed removal and pin changes:** inspect `inventory(...)` first. The
`changes` list shows both fingerprints, instrument/timeframe compatibility and
the affected active/last-good instances. For an **in-memory rehearsal only**,
pass `upgrade_pins={strategy_id: (old_hash, new_hash), ...}` for every changed
pin to `rehearse_archive`, separately from the exact retired `pins` map.
The same two ACKs and a positive drain covering both groups are mandatory.
Rewritten instances use the target preset in SHADOW and retain any explicit
operating profile. Review effective sizing and limits, not just the saved
profile. This is not a target worker ACK, an activation path or authorization
to stage mixed bytes. Both durable archive staging and installed upgrade still
reject mixed transitions. Do not split the transition to bypass either gate.

When a sealed target **only** removes predecessor pins and the retired active/last-good
pair has already passed the offline preflight (`rehearse_archive`: trusted
predecessor, identical retired pair, both catalog-bound worker ACKs and a
positive drain receipt), use `forex_ai.strategy.archive_transaction` on an
isolated host copy; it never loads packages from CLI input or calls a broker.

- `stage_archive(...)` persists four fsynced copies under an explicit empty
  stage directory: original active/last-good and staged active/last-good, plus
  `archive-stage.json` with SHA-256 hashes and a deterministic `stage_id`.
  Live config files are only read; a non-empty stage directory is refused.
- `apply_staged_archive(stage_dir, active=..., prior_root=..., target_root=...,
  db=..., pins=..., apply=True)` never trusts the stage manifest as authority:
  under the strategy control lock it recomputes `rehearse_archive` from the
  trusted sealed prior/target roots, current active/last-good bytes, and fresh
  journal worker ACKs plus positive drain, then requires byte-for-byte equality
  with the stage. A missing database, stale ACK/drain, tampered/rehashed stage
  or changed source fails closed (`ARCHIVE_STAGE_NOT_REVALIDATED`,
  `ARCHIVE_ACK_REQUIRED`, `ARCHIVE_DRAIN_REQUIRED`, `ARCHIVE_DATABASE_UNAVAILABLE`,
  `ARCHIVE_SOURCE_CHANGED`). Only then does it write the existing
  `.pending-audit.json` paired barriers for active and last-good, rewrite both
  `strategy.yaml` and `strategy.last-good.yaml`, record
  `RELEASE_PACKAGE_ARCHIVE` in the journal and, only after that receipt is
  durable, clear both barriers and the archive marker; `ARM`, modes, ENTRY
  grants and presets are unchanged. Each attempt uses a fresh 256-bit
  `revision` nonce in the archive marker, both per-file barriers and the
  receipt. If the process fails after the files were written but before the
  receipt is durable, both config barriers and the archive marker are kept so
  ordinary config readers stay blocked with `STRATEGY_CONFIG_TRANSACTION_INCOMPLETE`
  and the call fails closed with `ARCHIVE_RECOVERY_REQUIRED`. `apply=False` is
  a preview.
- `rollback_staged_archive(..., prior_root=..., target_root=..., db=..., pins=...,
  apply=True)` requires the live pair to still match the exact staged hashes,
  a matching `RELEASE_PACKAGE_ARCHIVE` journal receipt anchoring `stage_id`,
  hashes and removed pins, valid sealed prior/target catalogs, and proof that
  the predecessor differs only by retired tombstones (no active strategy or
  non-RETIRED instance for removed pins). It restores the original bytes under
  the same paired barrier and records `RELEASE_PACKAGE_ARCHIVE_ROLLBACK`; a
  locally forged stage or an attempt that would revive access fails closed
  (`ARCHIVE_ROLLBACK_ANCHOR_REQUIRED`, `ARCHIVE_ROLLBACK_ACCESS_REVIVAL_FORBIDDEN`).
- If a crash interrupts the pair, `recover_archive_transaction(active, ...,
  apply=False)` reports `COMMITTED_SUCCESSOR_VERIFIED`,
  `RESTORED_PREDECESSOR_VERIFIED` or `MIXED_RESTORE_REQUIRED`. Recovery never
  trusts the archive marker alone: a committed successor requires the matching
  journal receipt (`db=...`) for the exact action, `stage_id`, pins,
  before/after hashes **and this attempt's `revision` nonce**. A stale receipt
  from an earlier archive, rollback or re-apply of the same stage does not
  match the marker's fresh nonce, so an unproven successor fails closed with
  `ARCHIVE_RECOVERY_COMMIT_UNPROVEN` and keeps both barriers and the marker.
  For `RESTORED_PREDECESSOR_VERIFIED` or mixed restore, `apply=True` requires
  `stage_dir=...` matching the marker's exact stage id, pins and before/after
  hashes; mixed restore writes predecessor bytes from that verified stage, not
  from the marker or sibling file. Missing or forged anchors fail closed with
  `ARCHIVE_RECOVERY_ANCHOR_REQUIRED` and leave files, barriers and marker
  untouched. `apply=True` for a proven committed successor clears the per-file
  barriers first, then the archive marker, only after revalidating each barrier
  and exact after-hash readback; unknown content or a mismatched barrier fails
  closed with `ARCHIVE_RECOVERY_CONTENT_UNKNOWN` /
  `ARCHIVE_RECOVERY_MARKER_INVALID` and keeps the barriers for review. This is a
  deliberate offline-copy transaction layer; it does not deploy, reset worker
  ACKs or authorize live activation.
- After applying on a real host, a new restart/rollback and worker ACK window
  is still required before claiming live migration acceptance; this module is
  the offline durable transaction layer, not deployment authorization.

### Backup and recovery evidence

The scheduled journal backup (`scripts/backup_db.py`) opens the source
read-only. It requires the supported physical schema, an account snapshot and
matching Owner binding. Missing, empty or unrelated databases must not replace
a good backup. Each writer owns a temporary file beside the destination and
validates the copy before publication. Check the actual result before relying
on retention. Restore a copy in isolation and compare identity, journal and
risk data; an integrity check alone does not establish recoverability.

The cutover coordinator performs a separate schema and journal check. New
cutover records preserve the pre-change `release-previous.json` pointer or
its absence. If final entry startup fails, verify the restored pointer,
active aliases, configuration, journal and worker identities together.
Do not infer that a second rollback is safe from a successful restart alone.
Older records without a saved pointer need independent predecessor evidence.

### Flat-account maintenance window

The updater waits for the cutover coordinator to finish recovery. Each journal backup and its SQLite check share a 300-second budget, checked between batches. Blocked OS calls can exceed this budget. If the operation stalls, inspect the maintenance marker and service logs before taking action. Never start a competing update or remove the marker to clear a timeout.

For a supervised manual update that requires a flat account, export `FOREX_AI_REQUIRE_FLAT_UPDATE=1` in the updater process. The manual preflight rejects either positions or pending orders, including at the post-fence check. A pending manual SL/TP attachment in the journal requires reconciliation before updating. Never clear the row or close a position to make the update pass. Verify the broker inventory again after activation. This flag does not cancel broker orders or prevent external manual activity.

### Linux oneshot drain and restart guard

Cutover and recovery stop managed timers, then check busy `forex-ai-*.service`
units, including standalone starts with no timer and oneshots still `activating`.
The **50-second wall-clock budget** covers timer stops, systemctl calls and
polling together. Only explicitly listed research jobs may be interrupted
besides the fenced entry worker. `RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT`
aborts the switch; let the worker finish and inspect its result before retrying.
Do not start jobs during cutover: the final check before moving aliases rejects
new work with `RELEASE_ONESHOT_STARTED_AFTER_DRAIN`.

`forex-ai-daily-audit.service` writes the previous UTC day's report directly.
Never stop or restart it to clear a timeout. Its persistent 00:05 UTC timer
does not guarantee replay of an already triggered run. On
`RELEASE_DAILY_AUDIT_FAILED`, inspect the unit journal and verify the complete
`YYYY-MM-DD-daily-audit.md` for the affected UTC date. If needed, regenerate
that date with `scripts/run_daily_agent_audit.py --date YYYY-MM-DD` using the
intended journal and output directory before retrying.

The coordinator rechecks service types before bulk stop and restart, including
recovery. `RELEASE_ONESHOT_IN_PERSISTENT_SET` or
`RELEASE_UNCLASSIFIED_BUSY_SERVICE` requires checking the installed unit type
against the release and recovery inventory. Do not force a restart or remove
the cutover marker to bypass the guard.

### News ingest cutover (webhook replaces the Telethon producer)

When crossing from a legacy news daemon to the webhook, the producer and its worker both change. Treat the unit set as part of the cutover, not a config detail:

- **Units:** the Telegram news daemon unit (`forex-ai-telegram-news.service`) is disabled/removed; `forex-ai-macro-pass1.service` (`scripts/run_macro_pass1.py`) is enabled as the only Pass 1 consumer. Verify the actual enabled/active set before and after cutover; do not leave both running — the daemon would write the legacy pending table the new worker never reads.
- **Migration:** `macro_pass1_pending_v2` and the `(source_id, external_id)` unique index are additive; first open of the store carries any in-flight legacy `macro_pass1_pending_v1` rows forward. Nothing rewrites `macro_news_dedupe_v2` news content and no news/article table is dropped, so this is not a cross-schema rollback.
- **Secrets:** `$HOME/.config/forex-ai/news.env` (mode `600`, `NEWS_INGEST_API_KEY`) is operator-owned; the update must not overwrite, print or relocate it. The sender is reconfigured with the same key in the same window; until then the route returns `401` or `503`. Reconcile the sender outbox before and after rotation; a rejected request is not persisted by the receiver.
- **Rollback to a pre-webhook bundle:** this brings back the Telethon daemon and a gateway without `/api/news/ingest`, so the sender gets a gateway 4xx and stops by contract. News rows and `macro_flows_v2` stay readable, but pending `macro_pass1_pending_v2` work is not consumed by the old worker and there is no automatic replay; re-delivery after a later forward cutover answers `202 DUPLICATE` without re-queuing Pass 1. Decide explicitly whether to drain Pass 1 before rollback, and keep the frozen bundle + positive `202` readback as the acceptance evidence. A failed news cutover does not authorize ARM, execution enablement or a DB restore.

## Release-to-update lifecycle

1. An authorized maintainer aligns the package and owner metadata with the
   next patch or explicitly approved `.0` opening under [version policy](VERSION_CONTROL.md),
   then commits on reviewed `main`. Existing published tags are immutable.
2. On push/PR, `.github/workflows/ci.yml` tests Python and frontend independently.
3. A **pushed annotated tag** triggers `.github/workflows/release.yml`.
   The release workflow checks tag, HEAD SHA, sequential version policy, package
   metadata, frontend source hash and UI release ID; then builds a Python wheel
   and compiled UI in CI, packages only tracked public source with those assets,
   records per-file hashes and archive SHA-256, and publishes GitHub Release.
4. Production update is **opt-in only**. The deployment job requires
   `FX_AI_AUTODEPLOY=true`, an appropriately protected
   `fx-ai-production` environment, and a dedicated `fx-ai-deploy` self-hosted
   runner on the provisioned runtime host under the operator account. Without
   those prerequisites, publication does not install anything.
5. The deploy job verifies the downloaded artifact **before touching runtime**,
   checks out the exact tagged commit separately, injects the tested UI/wheel
   without modifying the shared development checkout, runs
   `scripts/deploy_local.sh check`, then `scripts/deploy_local.sh update`.
6. `update` holds the existing exclusive release lock and invokes the
   read-only `scripts/update_policy.py` decision before staging. It uses
   `deploy_local.sh` and `release_bundle.py` for all existing validation,
   account preflight, entry fencing, drain, DB backup, immutable staging,
   whole-bundle cutover, runtime probes, and rollback. No new activation engine.
7. When verification succeeds, read back the exact served release ID, bundle
   fingerprint, frontend files, worker process identities, service health and
   the journal state. A successful tag or upload is **not** deployment proof.

## Scheduled pull from GitHub (Linux demo, opt-in)

The `fx-ai-auto-update.timer` ships disabled. It is separate from publish-time
`FX_AI_AUTODEPLOY`; leave that immediate deployment lane off on a host using this
schedule. The first scheduled-capable release must be installed and verified
through the supervised release path. Do not install the scheduler into a drifted
or unverifiable predecessor bundle.

As the dedicated FX-AI OS user, `09 / OWNER CONTROLS` (or manual installation into
`~/.config/systemd/user/`) manages `fx-ai-auto-update.{service,timer}` and
`fx-ai-update-now.service`. `config/update-channel.json` defines the release source:

- **Public Edition (`SlncTrZ/FX-AI-Public`, `requires_token: false`):** queries and
  downloads verified GitHub Release bundles directly over Python HTTPS **without any
  token, `gh` CLI, or `git` checkout**. End-users can toggle **AUTO UPDATE: ON/OFF**
  or click **UPDATE NOW** directly in `09 / OWNER CONTROLS`.
- **Private Full Edition (`SlncTrZ/FX-AI`, `requires_token: true`):** requires an
  operator-owned `~/.config/forex-ai/github-release-token` file with mode `0600`
  (`Contents: read` on `SlncTrZ/FX-AI` only). Do not put credentials in timer
  drop-ins, source, shell history, browser payloads, or logs. `FOREX_AI_DB_PATH`,
  `FOREX_AI_CONFIG_DIR`, or `FOREX_AI_UPDATE_REPO` may be set in `auto-update.env`.

`PUBLIC_SYNC_TOKEN` is a GitHub Actions secret on the private source repository.
It lets the publishing workflow write the sanitized snapshot to the public
repository. It is separate from the Private Full read token and is never
required on a Public Edition installation.

Default schedule: **Sunday 03:00 Asia/Ho_Chi_Minh (UTC+7)**. To change it per
host, run `systemctl --user edit fx-ai-auto-update.timer`, using a drop-in like:

```ini
[Timer]
OnCalendar=
OnCalendar=Sun *-*-* 03:00:00 Asia/Ho_Chi_Minh
Persistent=false
```

Validate the expression with `systemd-analyze calendar`, then explicitly opt in:

```bash
systemctl --user daemon-reload
systemctl --user enable --now fx-ai-auto-update.timer
systemctl --user list-timers --all fx-ai-auto-update.timer
journalctl --user -u fx-ai-auto-update.service
```

A missed run is not caught up. To disable future runs use
`systemctl --user disable --now fx-ai-auto-update.timer` (or toggle **AUTO UPDATE**
off in `09 / OWNER CONTROLS`, backed by `GET/POST /api/owner/auto-update`); do not
kill an in-flight cutover. Clicking **UPDATE NOW** (`{"action": "run_now"}`) checks
whether a newer verified annotated release exists; if already current it reports
`UP_TO_DATE`, otherwise it launches `fx-ai-update-now.service` asynchronously in an
independent systemd cgroup (requiring a bound account, a drained journal and
readable broker inventory). Enabling or triggering from `09 / OWNER CONTROLS` requires
Owner authentication, a matching `X-Forex-AI-Release` header, and an un-fenced
runtime without an active local hotfix (plus `github-release-token` only when
`requires_token: true`). A newer stable release must match the remote annotated tag,
CI archive/checksum, file hashes, wheel and stamped UI; the release coordinator owns
the validated cutover (including atomic sync of newly shipped or unmodified systemd
user unit files), verification and recovery.

Unattended installation is **demo-only** for this first rollout. Both **ARM**
and **DISARM** are eligible: the updater never changes the operator's saved
trading controls. It still requires a bound demo account and a verified predecessor.

**UPDATE NOW (manual lane)** proves the same broker binding, readable inventory and
drained journal but is **not** demo-only. It has no implicit offline exception:
a disconnected broker, missing account identity or absent owner binding blocks
the update. An offline update needs a separately documented Owner decision, not
a silent pass.

Both lanes allow open positions and pending orders with broker-side SL/TP.
The updater counts them (`observed_positions`, `observed_pending`) without
revalidating individual SL/TP levels. Unresolved execution (`SEND_STARTED`,
`UNKNOWN`, in-flight reservations or a pending Owner close) still blocks cutover
with `SCHEDULED_UPDATE_UNRESOLVED_EXECUTION`. Unverifiable broker identity or
inventory blocks it with `SCHEDULED_UPDATE_BROKER_UNVERIFIED`.

Both updater lanes select one explicit mode signal (`FOREX_AI_SCHEDULED_UPDATE`
or `FOREX_AI_MANUAL_UPDATE`, never both) and repeat the full broker binding,
inventory and drained-journal check after the fence and worker drain,
before any alias moves. The release fence temporarily blocks new entries during
cutover. The fence is lifted only after verified activation or recovery. The
historical direct supervised coordinator (`deploy_local.sh update`) and the
rollback/resume recovery paths keep their existing behaviour and are not
classified as either updater lane. No automatic order close, package upgrade
opt-in, or change to the real-account approval route. If anything is unverified,
the job reports the blocker and leaves the currently active release in place or
follows the coordinator's fenced recovery procedure.

## Update decisions and fail-closed outcomes

| Decision/error | Agent response |
| --- | --- |
| `UPDATE_REQUIRED` | Continue normal production preflight and controlled cutover |
| `ALREADY_CURRENT` | Idempotent no-op; do not reinstall or restart |
| `UPDATE_EXISTING_INSTALL_REQUIRED` | This is not a first-install path; require separately approved bootstrap |
| `UPDATE_COMPONENTS_OUT_OF_SYNC` / `UPDATE_ALIAS_BROKEN` | Stop; inspect Core/Owner/Monitor/venv aliases, do not relink blindly |
| `UPDATE_RECOVERY_REQUIRED` | Stop; reconcile the pending release maintenance fence first |
| `UPDATE_ACTIVE_RELEASE_UNVERIFIED` / `UPDATE_ACTIVE_RELEASE_MISMATCH` | Stop; inspect sealed manifest/bundle and installed integrity |
| `UPDATE_IMMUTABLE_TAG_CONFLICT` | Stop; refuse same tag with different SHA |
| `UPDATE_DOWNGRADE_REFUSED` | Stop; any downgrade requires an explicit recovery process |
| `RELEASE_SCHEMA_ROLLBACK_COMPATIBILITY_REQUIRED` | Stop; no cross-schema automatic rollback |
| `RELEASE_ROLLED_BACK` / `RELEASE_FENCED_ROLLBACK_FAILED` | Verify previous bundle or maintain the fence and reconcile; do not ARM |

The decision uses **both** tagged commit identity and active sealed bundle
identity, all three component links and the managed Python environment. It never
blindly updates an unprovisioned or partially fenced host.

## Commands and responsible boundaries

On a provisioned, appropriately authorized host, using a **verified, clean,
detached tag checkout** and the matching artifact environment:

```bash
# Read-only source/artifact validation; may execute tests.
bash scripts/deploy_local.sh check

# Explicit production action. Use only after approval.
bash scripts/deploy_local.sh update

# Observe active bundle paths and maintenance fence.
bash scripts/deploy_local.sh status
```

The CI runner supplies `FOREX_AI_DEV_ROOT`,
`FOREX_AI_RELEASE_WHEEL_PATH`, `FOREX_AI_RELEASE_WHEEL_SHA256` and
`FOREX_AI_RELEASE_REQUIRE_SYNC=1` from the **same** verified workflow artifact.
Do not fabricate these inputs or reuse artifacts from a different tag. The
`update` action is not a Git fetcher; tag discovery/build/publish is owned by
GitHub Actions. Manual first install remains `first_install.py bootstrap`, with
independent authorization and account provisioning.

Production environment and journal belong to the operator. Do not overwrite
`~/.config/forex-ai`, an account fingerprint, the Telegram alert notifier's
Telethon sessions, the news ingest key (`news.env`), live database, external
provider credentials or operator-owned service overrides. Neither CI nor
update authorizes broker orders, execution enablement or automatic ARM.

If a maintenance fence remains, inspect it before choosing **authorized**
`bash scripts/deploy_local.sh rollback` or
`bash scripts/deploy_local.sh resume`. No automatic rollback across
incompatible database schemas; never discard un-reconciled broker intents.

### Observation checks after cutover

Verify `systemctl --user list-timers --all forex-ai-steward-agent.timer` and inspect `journalctl --user -u forex-ai-steward-agent.service` for the last run. Expect `00,04,08,12,16,20:15 UTC` (every four hours). Preserve the operator's `FOREX_AI_STEWARD_MODE` (`SHADOW_ONLY` by default) and `FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` / `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES` (5 minutes each by default). Install the revised calendar user units without overwriting operator drop-ins; verify startup/15-minute refresh and `/api/economic-calendar` before relying on live entry admission.

Check `candles_latest.json` per symbol: a full snapshot has 50 closed bars on each of M1/M5/M15/M30/H1/H4. For rollover/weekend gaps, compare the previous bar's close with the next open. Use the [triage matrix](TROUBLESHOOTING.md) to distinguish missing data from an expected entry gate or Steward fallback.

### Compare execution evidence after a release

Run `python scripts/forward_evidence.py --help` from the source tree. Supply the independently recorded SHA-256 of the exact input bytes, the 40-character release commit, a pseudonymous account digest, a package pin, and timezone-aware interval bounds. Pipe a JSON array (up to 16 MiB and 10,000 records) to stdin. Each record contains `session` (`ASIA`, `EUROPE` or `US`), `pin` and `chain` (`fxai.execution_chain.v1`; see `tests/test_offline_execution_receipt.py` for a synthetic example).

Review the exporter, session labels and package attribution separately. The report counts coherent single-entry, single-exit bot executions once and sums reconciled net amounts within each session and currency. It lists rejected and excess-risk records separately. A successful process exit means the report was generated; check `accepted`, `verdicts` and `NO_SAMPLE` before interpreting the result. The report cannot authorize activation or verify broker provenance.

## Required agent handoff

For any agent asked to install, update or fix CI/CD:

1. Read `README.md`, `docs/CI_CD.md`, this runbook,
   `docs/DEPLOYMENT_GUIDE.md`, `docs/VERSION_CONTROL.md`, and inspect
   `scripts/ci_release.py`, `scripts/update_policy.py`,
   `scripts/deploy_local.sh`, `scripts/release_bundle.py` **from disk**.
2. Inspect `git status` first. Respect concurrent UI/strategy work and never
   reset, clean, rewrite tags, delete runtime data, or change release identities
   as a shortcut. Do not place credentials in chat, logs, CI artifacts or KB.
3. Run focused regression tests for update decisions, artifact tampering and
   rollback. Run the full locked Python/UI suites in isolated Linux
   environments; record missing dependencies/skips separately from passes.
4. Before tagging: check next tag policy, commit the **next** matching version
   metadata, ensure full CI green, then obtain required release approval.
   Older tags with stale package metadata cannot be retroactively repaired.
5. Before production: confirm runner, tag ruleset, protected environment,
   operator account, active aliases, MT5 account identity, compatible schema,
   no unresolved order intents and a verified rollback path.
6. Never claim success from CI alone. Record source SHA, tag, wheel/archive
   hashes, target release ID, cutover health, UI/API readback and whether a
   rollback/fence was needed, without private data.

## Observed production installation — 2026-11-18

The published GitHub Release `v0.2.4` passed backend, Windows and frontend
release gates; its archive checksum and the built-in artifact verifier passed.
The operator subsequently installed its sealed bundle on the documented production host, verified
at `v0.2.4:c288cbe4d8b62599ec3683d9a657d5f72f83dc04`.
Read-only inspection verified release seal, manifests, UI stamp, matching
Core/Owner/Monitor/venv aliases, and functioning D3/missed-quote services.
See the dated [deployment receipt](../STATUS.md).

**Do not confuse this with CI auto-deploy.** The `v0.2.4` release workflow's
production deploy job was **skipped**; the operator performed the install
separately. No new full production-host test suite or broker-forward fill
acceptance was recorded. The old flat tree was not kept, so there is
**no local previous release bundle for rollback**; before any subsequent
`update` the operator must verify a recoverable rollback/forward path and
authorize cutover. The read-only documentation verification did not change
ARM, broker, V0, unit files or the production journal.

**Update 2026-11-18 (evening):** the operator has since installed `v0.2.9`
(release identity `v0.2.9:44334b78b557c402ebcf1ea7095708c0bf42f9c3`; `current`
now points at `releases/v0.2.9-20261118T103958Z-44334b78b557`). The `v0.2.4`
and `v0.2.7` sealed bundles are retained under `~/apps/forex-ai/releases/`,
so a previous-bundle rollback path now exists for a subsequent `update` —
the 'no local previous release bundle' limitation above applied only to the
`v0.2.4` install. No new full production-host test suite or broker-forward
fill acceptance was recorded for `v0.2.9` either.

### MT5 container state across updates

An update swaps the release bundle and aliases only. It does not recreate the
`forex-mt5` container, change the pinned image in `config/mt5_image.txt` or
migrate the `forex-mt5-wineprefix` volume. A release that ships a changed
`scripts/mt5_container_entrypoint.sh` therefore takes effect only when the
container is recreated under an authorized maintenance window; `restart`
alone reuses the old entrypoint. After any such change, re-prove terminal IPC
(`initialize`, `version`, `terminal_info`, account observed) and record the
terminal build and Wine version. A running container, an open port or a
visible terminal window is not cutover acceptance. Container/Wine recovery is
separate from the update decision table above and never authorizes ARM,
execution enablement or a journal restore.

## Capital profile compatibility during update

Before separately approved cutover, verify original/preset/Operating Profile lineage, config and financial ACK compatibility, account-native HWM checkpoint migration, active/UNKNOWN reservation/claim continuity and certificate grant/expiry enforcement. Preview fresh/last-good references under existing lock/marker. A fallback that loses a current profile, tombstone, valid grant or uncertain exposure is not safe rollback; retain protection and fence ENTRY until reviewed compatibility and positive readback. Current source atomic reallocation and focused CAS tests are not installed migration acceptance. See [Strategy Authority](STRATEGY_AUTHORITY.md), [Strategy Controls](STRATEGY_CONTROLS.md) and [Runtime Policy](RUNTIME_POLICY_CONTRACT.md).
