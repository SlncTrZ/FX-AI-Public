# Strategy controls, revisions and worker acknowledgements

Classification: SOURCE CONTROL API CONTRACT. [Strategy Authority](STRATEGY_AUTHORITY.md) governs FX-AI-managed risk profiles and global limits. [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) governs ARM/TRADE. Existing legacy API and schema4 staging describe source, not conformance. Configuration acceptance is not broker-fill evidence.

## Authentication and release boundary

The Owner HTTP gateway authenticates its own Owner credentials and enforces request origin/session controls. It must not reuse the Viewer credential. The backend Unix socket is a trusted local-principal boundary, not a second Bearer-token authentication service. Processes running under the backend's OS identity must be trusted; strong Viewer/Owner process isolation requires separate OS identities and deployment access controls.

`POST /api/strategy-mode` changes an existing instance's `run_mode` (`trade` or `shadow`; `observe` is accepted only for schema < 3 files). It requires `strategy_id`, `revision`, and optionally `instance_fingerprint`.

`POST /api/owner/instance-config` updates allowed financial inputs and/or mode through CAS; schema4 Original Preset, exact instrument/TF and version are immutable. It requires `revision` and `instance_fingerprint`. New scoped instances use package_lifecycle preview/confirm with `instance_fingerprint: "NEW"`; legacy creation is not a generic schema4 loader.

Both routes require the exact `X-Forex-AI-Release` identity of the current sealed bundle. Missing bundle identity or mismatched identity is rejected. `POST /api/control/arm` also checks release and worker readiness. `GET/POST /api/owner/auto-update` lets the authenticated Owner inspect, toggle the weekly `fx-ai-auto-update.timer`, or trigger **UPDATE NOW** (`fx-ai-update-now.service`) from `09 / OWNER CONTROLS` (token-free on the Public Edition `SlncTrZ/FX-AI-Public`, requiring `X-Forex-AI-Release` on write, refusing Viewer access, and never exposing credential bytes). Authenticated emergency `DISARM` and `KILL` remain available without matching release identity; neither authorizes a new entry.

Payloads are bounded to 2,048 bytes. Revision and instance fingerprint mismatches return conflicts. Account identity, release and execution integrity are technical boundaries; Owner financial authority is defined in [Strategy Authority](STRATEGY_AUTHORITY.md).

### Operator errors: code and message

JSON error responses keep the stable `error` code and the HTTP status for automation. A separate `message` field gives a short, plain-language description for the operator. For example:

```json
{"ok":false,"error":"AUTH_TOKEN_MISSING","message":"Không tìm thấy token trong cấu hình."}
```

The dashboard shows the message first and keeps the code in **Chi tiết lỗi**. Unknown codes use a neutral message. Neither layer reports exception text or credentials as the cause. Workers, journals and automation still use the original reason codes to identify the outcome.

## Saved, applied and effective states

The UI separates desired, saved, worker-applied, effective and readiness states. Current HTTP `/api/strategy-mode` and `/api/owner/instance-config` require verified worker revision ACK; the mode UI sends `verify_ack:true`. Explicit non-true `verify_ack` is rejected as `WORKER_ACK_REQUIRED` before mutation. Bounded ACK verification defaults to 30 seconds (validated timeout up to 60 seconds for regular mode/config). Timeout/mismatch follows guarded rollback; lifecycle stop operations use the distinct retain-stop rule below. Direct isolated helper opt-outs are not public API authority. After a lost response, re-read saved revision and ACK; do not blindly retry.

A wake-up notification is not an applied revision. If the OS denies a wake socket, `reload_notified` can be false while normal polling still delivers the revision. The lightweight journal probe only identifies pending work. It cannot approve or roll back a change. Success requires a full read of fresh `STRATEGY_CONFIG_APPLIED` receipts from both `candidate_scanner` and `execution_worker` matching the target revision, catalog, registered instances, fingerprints and modes. A read failure at the deadline is not success; inspect the rejection and restored revision before retrying.

Financial projection in `dashboard/strategy_controls.py` uses the same `resolve_instance_capital_policy` and symbol-specific RiskProfile as the scanner, with verified current account binding/mapping. `capital_profile.status` is SAVED_PREVIEW, CONFIG_ACKNOWLEDGED, FINANCIAL_ACKNOWLEDGED or UNAVAILABLE. FINANCIAL_ACKNOWLEDGED requires config ACK and a fresh receipt (at most 30 seconds old) from each worker matching the instance, revision, account, broker symbol, risk profile and effective policy fingerprints. This attests the account-scoped base policy; candidate-specific sizing, revalidation and ENTRY authority are checked separately. Saved inputs may still be shown when effective account context is unavailable. Portfolio LIVE requires fresh account-scoped broker inventory, complete native-money pricing and the durable reservation ledger; UNAVAILABLE is not zero budget or exposure, and the response reports the account HWM checkpoint provenance separately. Dashboard Fund Compliance and ENTRY use the same evaluator and configured reset window. An explicitly configured but unreadable/malformed rulebook or unverified reset/HWM evidence cannot be treated as no rulebook or as compliant.

Workers do not interrupt an in-flight broker call to reload. A notification requests the next serial invocation; periodic invocation remains the fallback. Slow or unavailable workers therefore produce pending/late ACK, not optimistic success.

Instance permission is resolved from the originating candidate's `instance_id` and fingerprint, not from the mode of an unrelated canonical sibling. Research-only capabilities remain ineligible for TRADE.

## Crash-safe YAML and audit changes

A filesystem rename and SQLite commit cannot be one cross-resource transaction. Owner mutations now persist a `strategy.yaml.pending-audit.json` barrier before changing either resource. The barrier contains hashes and revision identity, not the YAML contents. Strategy loaders refuse the in-progress or crash-interrupted configuration; ordinary successful commit or rollback clears the barrier durably.

If a process terminates between the YAML change and its audit commit, new entries remain blocked. Do not remove the barrier manually to resume trading. Restore the verified predecessor, or independently establish that the successor has the matching committed audit evidence, then use the explicit recovery utility with a reviewed current-file SHA-256:

```bash
python scripts/recover_strategy_config.py \
  --config /absolute/path/strategy.yaml \
  --db /absolute/path/forex.db \
  --expected-sha256 '<reviewed-current-file-sha256>'
```

The default is verification/preview under the control lock. `--apply` only clears a verified barrier; it does not change the YAML, ARM, broker state or risk reservations. Unknown content or unproven audit commit is refused.

## Package lifecycle controls — target and current staging

Follow [Strategy Protocol §0.2](STRATEGY_PROTOCOL.md#02-strategy-package-lifecycle-policy--owner-approved-direction-2026-11-25) for the authoritative lifecycle. UI actions must distinguish **install package**, **create instance**, **toggle TRADE/SHADOW**, **stop evaluation/remove instance**, **retire package**, and **physical uninstall after drain**. A catalog row, valid hash or successful config save does not grant TRADE. Local schema4 staging now exposes a read-only dynamic `package_catalog` in `/api/strategies` with sealed bundle fingerprint, exact instrument/TF/version and opaque package/preset hashes, REGISTERED versus CONFIGURED and actual worker-applied receipt. No proprietary paths or raw parameters. Protocol 2 worker ACK requires same sealed catalog and exact configured identities/fingerprints/modes; no required unrelated Built-ins. Schema3 retains protocol 1. The authenticated, release-fenced Owner endpoint implements logical lifecycle; the cockpit does not mount a package catalog. Uploading package bytes and physical uninstall are not supported there. Installed pin upgrades go through the separate [release cutover path](UPDATE_RUNBOOK.md#installed-package-upgrade-explicit-operator-opt-in). Editable Operating Profiles remain separate.

- **New:** bind a reviewed release pin, exact package/version and one canonical instrument/decision TF; create a distinct SHADOW instance. Do not add unrelated required types. Use CAS, durable audit and real ACK; package import never selects TRADE.
- **Edit:** Original Preset immutable; separate typed Owner financial inputs and fingerprints per [Strategy Authority](STRATEGY_AUTHORITY.md). Schema4 `operating_profiles` stores overrides consumed by central scan/fresh resolver. Preserve certificate scope, CAS/audit/ACK; risk edit never changes Alpha/SL/TP. Scope/version needs a qualified package. Financial ACK/editor/browser/adapter acceptance remain open.
- **Remove:** TRADE→SHADOW stops new live entries but still evaluates/simulates. Removal/pause from active set stops that instance's new evaluation as well. Retirement blocks all affected ENTRY paths; positive drain/reconcile and archive are required before physical uninstall. No automatic close/cancel/resize, global control changes, history deletion, position reassignment or release of UNKNOWN exposure.
- **Upgrade/rollback:** preview affected identities and exposure, verify a new sealed version, perform Owner CAS/serial worker switch, display actual applied revision; preserve old protective policy/ownership and deny stale unsent approvals. Rollback must not resurrect retired/revoked entry eligibility.

### Schema4 package lifecycle request (local staging)

POST `/api/owner/instance-config`; use existing Owner authentication, release header and CSRF checks. Strict request keys:

```json
{
  "operation": "package_lifecycle",
  "action": "add",
  "preview": true,
  "revision": "<current config fingerprint>",
  "catalog_fingerprint": "<current sealed bundle fingerprint>",
  "strategy_type": "<registered package ID>",
  "package_fingerprint": "<exact manifest SHA-256>",
  "instance_id": "<new unique ID>",
  "instance_fingerprint": "NEW"
}
```

For pause/resume/remove use existing instance ID and its exact fingerprint. For retire/upgrade/uninstall omit instance ID/fingerprint; scope is the exact package pin. Preview returns affected frozen identities, journal-reference counts, proposed revision, blockers, can_apply, preview_fingerprint, drain_status and physical_uninstall_allowed false. Drain is DRAINED only with a fresh same-account broker capture explicitly showing zero open positions and zero pending orders and no blocking journal references; without proof it is UNVERIFIED. Drain is informational, excluded from logical preview identity, and cannot authorize physical uninstall. Preview does not edit config/journal. To confirm send the same request with preview false and returned preview_fingerprint; stale CAS or altered scope is rejected. No parameter, symbol, mode, path, reset field or caller ACK override accepted. Default wait 30 s for actual scanner/executor ACK. On failed Add/Resume ACK restore previous config with audited rollback; on failed Pause/Remove/Retire ACK retain the stop as SAVED_PENDING_ACK, never automatically resume. Re-read authority after a lost response.

The schema4 lifecycle map retains inactive full original spec and state PAUSED/DRAINING/RETIRED plus retired package pin tombstones. No inactive instance is in the active evaluator set; its frozen SHADOW origin replays only prior virtual positions using existing simulator. No new live permission, broker close/cancel/modify, reservation release or deletion. A package may still be loaded for provenance while retired; physical uninstall requires a separate accepted release migration. Upgrade/uninstall preview cannot be applied. Last-good auto fallback is disallowed for managed/unreadable package config; explicit recovery only. Protocol2 ACK includes inactive receipts/retired pins. Legacy API cannot create/resume missing schema4 IDs. Reviewed source inventory is derived from [Strategy Catalog](STRATEGY_CATALOG.md); pin integrity is not qualification. No installed lifecycle, positive drain, browser/installer acceptance or live runtime change is established.

Package release cutover also fences this endpoint inside the exclusive config lock, including a request that passed HTTP preflight before the maintenance marker was set. Lifecycle API upgrade/uninstall stays preview-only. Installed pin replacement is available separately as an opt-in release cutover with positive drain and a SHADOW transition; see [Update Runbook](UPDATE_RUNBOOK.md). Ordinary releases do not silently replace a referenced origin or erase a retired pin.

### Operator CLI: add a SHADOW instance from an installed pin

```bash
python -B scripts/install_shadow_package.py \
  --origin https://<owner-gateway> --username <owner-login> \
  --strategy <registered-package-id> --instance <new-instance-id> \
  --pin <reviewed-manifest-sha256>
```

The command previews by default. To apply, add `--apply` and type the exact instance ID at the prompt after reviewing the release, pin and revision. The password is read from a hidden terminal prompt; the authenticated session is not saved to disk. Use the exact HTTPS Owner origin for the intended host. The command uses the same release- and revision-fenced Owner endpoint as the UI, never copies a template onto the host, and does not install code or grant TRADE. The package must already be in the installed, verified catalog. The existing endpoint notifies the configured scanner and executor (including its service-start fallback when a worker socket is missing); use `--apply` only on a host where that normal worker operation is authorized.

`APPLIED_SHADOW` means a separate read-back matched the sealed release, new revision, exact instance and both configuration ACKs. This is not financial ACK or broker permission. On `APPLY_UNCONFIRMED`, refresh `/api/strategies` before considering any retry; the CLI does not resend confirmation. Physical uninstall and archive are not provided by this command.

## Supported scope

`MACRO_EVENT_BLACKOUT` gates new entries at scan and `fresh_revalidate`. `FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` and `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES` each default to 5 minutes; missing, invalid, stale, or unverified calendar coverage blocks new entries.

`FOREX_AI_STEWARD_MODE` defaults to `SHADOW_ONLY` (audit only). `RANKING_ACTIVE` applies `priority_delta` in [-15, +15] and permits SHADOW demotion for at most 25% of eligible buckets (zero for three or fewer). Advice expires after 6h; new `lessons` supersede earlier rows for the same bucket. See [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md) for intervention evidence and automatic fallback.

Obsolete OPEN SHADOW virtual rows appear read-only in the cockpit's `STALE SHADOW SCOPES - INVENTORY ONLY` section. Finalizing reviewed obsolete rows to the deterministic terminal reason `CLOSED_PIN_CHANGED` is only an explicit offline operator action via `scripts/migrate_shadow_scopes.py` (preview first, then `--apply --plan-fingerprint`); it is not a dashboard action or endpoint. See [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md#contract) for the exact guards, atomic audit and stale-plan rejection.

The authenticated Owner Steward configuration surface (`GET /api/owner/steward-config` and the `steward_config` preview/apply operation) supports fail-safe `SHADOW` (`SHADOW_ONLY`) and opt-in `ACTIVE` (`RANKING_ACTIVE`) through CAS revisions and scanner ACK fencing. `ACTIVE` preview/apply is denied without the pre-existing `FOREX_AI_STEWARD_MODE=RANKING_ACTIVE` ceiling; apply also requires sufficient valid scoped real outcome evidence and an exact scanner ACK for the new revision before activation. A hand-edited or forged ACTIVE config file, even with a consistent revision hash, fails closed without the matching authenticated Owner apply record. Missing ceiling, stale/wrong ACK, stale revision, insufficient/unverified evidence or any unverified condition falls back to `SHADOW_ONLY`; switching to `SHADOW` fences old active advice immediately, including late receipts. Durable config never intervenes in positions or risk, and legacy `FOREX_AI_STEWARD_MODE`/CLI behavior remains only when no durable Steward config file exists.

In schema 3 the non-trade mode is `shadow` (legacy `observe` still evaluates a strategy where it survives in older files; it is not a DISABLED state). Removing the last configured instance of a required type is not a supported generic uninstall operation. Adaptive Grid DCA is hard-retired by Owner (2026-11-24); new canonical/alias/named instances are rejected, not SHADOW-enabled. Legacy basket policies and ownership stay frozen for guarded reconciliation; explicitly drain and migrate config before any deployment. Macro Fundamental uses risk_budget with configurable percentage (default 2% equity/entry). See [Runtime policy contract](RUNTIME_POLICY_CONTRACT.md) for symbol scope, risk precedence and reduce-only permission.

## Package authority controls

[Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md): exact reviewed pin and package scope are required for ENTRY. Separate certification, expiry and renewal are retired. New instances start SHADOW; later explicit TRADE still requires Owner action, binding, applied ACK and financial/technical gates. Source mode support is not production activation.
