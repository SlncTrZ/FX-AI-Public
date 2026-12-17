# Runtime policy, instrument identity and protection contract

Classification: CANONICAL RUNTIME CONTRACT WITH LEGACY SOURCE NOTES. [Strategy Authority](STRATEGY_AUTHORITY.md) owns financial authority for all strategies; this document owns account permission, broker identity and protective lifecycle. Policy is not source/runtime acceptance.

## Configuration authority

Resolve financial profiles and limits according to [Strategy Authority](STRATEGY_AUTHORITY.md). Existing risk.yaml, sizing-policy.json, LAB-native sizing and environment inputs are source compatibility facts, not competing financial authorities. Old LAB exemption is superseded. Preserve account-native units, profile/approval provenance and frozen management lineage. Level/V0/equity remains an auditable reference; level_policy values are compatibility identifiers. Profile/Level/certificate migration and runtime acceptance remain OPEN. No live control changes implied.

## Instrument identity and strategy scope

The MT5 account-scoped resolver establishes canonical instrument to broker-symbol mapping and validates broker contract metadata. Market snapshots retain both identities; candidates and broker requests retain the exact broker symbol. Eligibility, symbol risk overrides, portfolio normalization and reservations consume the same mapping instead of guessing arbitrary suffixes independently.

**Phase 0 package contract (Owner direction 2026-11-25):** [Strategy Protocol §0.2](STRATEGY_PROTOCOL.md#02-strategy-package-lifecycle-policy--owner-approved-direction-2026-11-25) governs exact package addition, instrument/decision-TF identity, update and removal. No type-based/default symbol scope, multi-symbol wildcard, display-name inference or cross-asset fallback. Verify folder, manifest, metadata, preset, configured instance, account mapping, market/tick/contract, candidate/intent and fresh pre-send fingerprints. Existing-position protection/reconciliation is independent of entry eligibility. Current source has scoped schema4 bundled/last-good SHADOW templates and reviewed pins; installed migration and runtime acceptance remain open. Do not infer applied configuration or qualification from templates.

The strategy history planner aggregates requirements by configured instance and timeframe. Scanner/executor coordinators request the required native timeframes, reject missing capabilities/insufficient history, and do not admit a candidate using future bars. Conservative warm-up requirements are not a claim that every indicator has an analytically exact convergence length.

## Special strategy capabilities

`integration/strategy_runtime.py` supplies one bounded runtime context to the verified package evaluator; it does not choose an adapter by strategy name. `strategy/capabilities.py` supplies the common default shape, not a package-specific lifecycle eligibility gate. A pin does not prove support for partial close or other special exits. New shared execution semantics require a reviewed capability contract and regression evidence.

SuperNova's legacy fixed-lot and absolute quote-price SL/TP offsets and Macro's event/context sizing capabilities are source compatibility facts; see [Strategy Authority](STRATEGY_AUTHORITY.md) for financial ownership. Preserve geometry and context/capability mapping; broker money calculations are not a CENT-account price multiplier. No universal H1 rule or silent mode conversion. Kronos retired from active selection; not a service-decommission receipt.

These adapters support the current declared families. They do not claim generic atomic multi-leg execution. A new pair/basket family must define fill dependencies, partial-fill recovery, netting/hedging compatibility and risk ownership before being enabled.

## Retired Grid: legacy state isolation and guarded drain

Owner hard-retired Adaptive Grid DCA on 2026-11-24: no new Grid candidates, basket admissions or ENTRY dispatch; both canonical and legacy IDs are rejected by config and registry. Existing v17 tables and frozen account/broker-symbol/instance policy are retained only for reconciliation, historical attribution and controlled legacy drain. Before deployment, confirm exposure/claims/intents/reservations are resolved and explicitly migrate old config; a stale Grid entry is rejected, not silently removed or backfilled. Never drop/reassign historical rows or auto-close by upgrade.

An open basket cannot silently adopt a changed quota or policy fingerprint. Drain it with the guarded protection lifecycle before replacing its policy. Legacy baskets with no proven instance policy remain protected and block named-instance admission until explicitly drained; they are never reassigned based on a guess.

A candidate rejected after provisional basket admission may be compensated only when there is no active intent or account-scoped risk reservation. Unknown or sent exposure is not released by this compensation.

## Entry permission versus reduce-only protection

Scanner entry permission also requires no active `MACRO_EVENT_BLACKOUT` for the canonical asset. This gate leaves SHADOW tracking, `missed_setups_v1`, CLOSE, reconciliation and watchdog protection untouched.

**Owner decision SSOT-03 (2026-11-25):** Account ARM is necessary; qualified and applied strategy TRADE is sufficient at the strategy authorization layer. New/first-registered or newly migrated instances start SHADOW after actual worker ACK; a later ACK of explicit TRADE does not implicitly reset mode. No per-entry human approval, extra per-strategy ARM or forced dwell. Actual ENTRY also requires the existing execution flag, verified account/broker identity, no KILL/maintenance, fresh applied revision, a matching [reviewed package pin and scope](STRATEGY_CERTIFICATE_POLICY.md), effective [financial limits](STRATEGY_AUTHORITY.md) and technical dispatch validity. Existing KILL/DISARM and reduce-only protection remain binding; profile edits never change account ARM. [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md) is independent of mode.

`FOREX_AI_EXECUTION_ENABLED` controls entry execution, with explicit precedence: Owner override `execution-switch.json` (written only through authenticated Owner control with audit) → `FOREX_AI_EXECUTION_ENABLED` → root `execution_enabled` in `risk.yaml`. A valid Owner override wins even when the installer left the env flag at `0`; an unreadable, invalid, symlinked or non-regular override path fails closed as `OVERRIDE_INVALID` and never falls through to env/YAML. The same read/write route is available through the authenticated Owner gateway (owner role only; viewer denied). Enabling requires the journal to be DISARMED and never ARMs; ARM, account binding, verified package pin and scope, fresh revision/ACK and all other entry gates remain mandatory. `FOREX_AI_REDUCE_ONLY_ENABLED` is a separate explicit opt-in for guarded CLOSE/CANCEL protection when entry execution is disabled. Its default is false; no upgrade automatically enables it. This flag never authorizes ENTRY or weaker stops. Broker permission, fresh account binding, proven ownership and reconciliation remain required.

An expired pending order is canceled through the durable mutation lifecycle. An ACK is not a final cancellation receipt. The runtime reads back order/deal/position truth, retains risk on unknown outcomes, and does not blindly resend a cancellation. A fill racing with cancellation remains exposure. Broker symbol expiration capability is required before using a specified expiration mode; absent/unsupported capability is rejected rather than silently producing an indefinite order.

`CLOSE ALL` in the authenticated Owner console is an explicit one-time reduction on the confirmed set of open positions, including manual and managed positions. It binds the confirmation to the release, account, ticket, position identifier, side and volume. Only MT5 Hedging is supported: closes use the named position ticket and cannot fall back to an opposite-side market order on a Netting account. It uses the existing Execution or Reduce-only permission, fresh broker preflight and shared dispatch lock. Pending orders, ARM and KILL stay as they were; new entries can appear after confirmation. Ambiguous or partial sends stay quarantined; only same-account inventory and attributable exit deals certify full closure. The regular reconciler retains responsibility for strategy lifecycle and capacity.

For an unresolved SEND_STARTED/UNKNOWN entry, retaining capacity is intentional. Never delete reservations or use TTL alone to free it. Reconcile against the same bound account and broker history; if evidence remains insufficient, keep the quarantine and investigate under separately approved operator control.

Crash recovery uses both active and historical orders. A missing position or a partial exit does not by itself release capacity: the closure branch verifies the entry order, one position lineage, and a balanced entry/exit volume, with no surviving position identifier or working entry order. This is scoped to crash recovery; partial-fill/margin accounting across all lifecycle routes remains open.

## Execution/reconciliation hotfix after v0.2.4 (source only)

An account-level `ACTUAL_FILL_RISK_UNAVAILABLE` row cannot be treated as a broker
fill merely because an immutable **risk dispatch receipt** was written. Receipt
precedes `SEND_STARTED`; a controller failure may reject before any broker
send. Conversely, absence of a broker `SEND` row is **not** enough to certify
zero broker exposure after a crash or ambiguous send.

The guarded `reject_unsent_entry` transaction now stores immutable, scoped
`execution_unsent_rejection_proofs_v1` evidence only while its dispatch lock
has proved a pre-send REJECTED transition, no sent mutations/claims/tickets and
no broker SEND event. The account fill-risk gate can ignore an **unavailable**
fill-risk row only if this exact positive proof remains uncontested by all
subsequent evidence. Existing evidence is preserved. All uncertain, missing
proof, contradictory send, account mismatch, unresolved position, and legacy
rows **continue to block**.

In particular, a **pre-hotfix** production blocker does not automatically
gain an UNSENT proof when this schema is deployed. It needs separately
authorized, account-bound **broker order/deal/position readback** and an
auditable operator reconciliation. Do not manually DELETE/UPDATE its
`execution_fill_risk_v1` evidence or force ENABLE/ARM to bypass the guard.

The executor must select the **latest** Risk result for each candidate and
respect the latest admission decision; a still-valid earlier approval may not
override a later `PASS2_CONFIDENCE_LOW` or
`RESERVATION_IDENTITY_MISMATCH` rejection. Reservation idempotency binds
the original candidate, strategy, symbol, volume, loss, margin and account;
a drifted replay is rejected without overwriting another candidate's slot. A distinct guarded known-unsent promotion may allocate a verified same-lot fresh delta in its existing transaction; it is not a replay that changes ownership.
The worker logs allowlisted guard reason codes rather than an indiscriminate
`EXECUTION_GUARD_BLOCKED` or raw exception strings.

**Status:** code and isolated regression only. No operation on the live
journal, no broker order, no tag/release/cutover or runtime configuration edit
is implied by this source hotfix.

## Fresh financial dispatch and account evidence — current source

Source path: `integration/engine.py` -> `risk/broker_engine.py` -> `risk/exposure_capacity.py` + `risk/reservations.py` -> `integration/execution.py` / `execution/lifecycle.py` -> durable receipt and SEND_STARTED. Module paths relative to src/forex_ai; worker consumer scripts/execute_pending.py.

- Re-read exact applied configuration, account/symbol mapping, effective financial fingerprint, session window (fail-closed on validator error `SESSION_VALIDATION_UNAVAILABLE`, Owner update 2026-12-01) and risk profile at the known-unsent boundary; deny stale approval and stop immediately if `KILL`/`DISARM` commits before `SEND_STARTED`. Revalidation uses fresh account/tick age, native loss/margin and broker exposure.
- Allocate as specified in [Strategy Authority](STRATEGY_AUTHORITY.md#account-native-exposure-and-known-unsent-allocation). No resizing approved lot. A claim and final lock protect intent refresh and receipt; delayed workers cannot overwrite sent intent.
- In `execute_pending.py`, `fresh_revalidate` checks `MACRO_EVENT_BLACKOUT` again before dispatch: scanner approval cannot carry an entry into a newly active window.
- Check current evidence, revision and verified package identity before SEND_STARTED. Lifecycle/receipt recheck allocated lot/loss/margin. Failure before send uses existing positive unsent proof; SEND_STARTED/UNKNOWN remains reconciliation-owned.
- Scanner admission and fresh promotion enforce configured instance order and aggregate open-risk quotas inside the reservation transaction. Only exact linked exposures count as instance-owned; unmatched exposure remains in account-wide checks. Fresh promotion uses the stricter of saved and freshly calculated quotas. SQLite atomicity is not broker atomicity. Installed effective-policy ACK, full partial-fill/margin accounting, instance realized-loss/drawdown and fund controls remain open. No latency SLA is inferred.

## Time and calendar policy

Session start/end parameters are UTC hours. The current 21/22 UTC rollover exclusion is a conservative policy, not a declaration of every broker's server timezone. Weekend cutoff/reopen uses the existing New York-aware market schedule. Daily and weekly account loss windows use UTC boundaries of the actual account capture. Neither server labels nor a browser clock redefine these policies.

Changing business-day/session semantics requires explicit configuration requirements and regression tests, including DST transitions. A UTC day is not inherently incorrect; it must be presented consistently in diagnostics and compared to broker reports using an explicit conversion.

**Verified market-closure gaps:** a missing bar interval remains a safety failure unless one explicit, Owner-reviewed closure entry in `config/market-closures.yaml` covers the whole missing interval for the exact canonical instrument (checked before any FX weekend/rollover heuristic; 24/7 crypto symbols never receive implicit weekend/rollover exemptions). Entries carry an id, canonical symbols, UTC start/end, reason, source and review timestamp; maximum closure is 18 hours (raised from 12 on 2026-11-28 for the single observed 16-hour BTCUSD broker-maintenance gap on FivePercentOnline-Real). The catalog is static and never fetched from the network. Absent, malformed, over-broad or out-of-window entries grant no exemption, and ordinary/unknown gaps remain `GAPPED_BARS` fail-closed. The start boundary allows a bounded 30-minute/one-bar pre-close aggregation tolerance so the last sampled bar may straddle the documented close; the reopen boundary must match the catalog. Accepted closures are recorded as `GAP_ACCEPTED_CLOSURE` with id/source/interval. The reviewed US Thanksgiving 2026 entry covers XAUUSD/XAGUSD 20:00-23:00 UTC (15:00-18:00 EST) for 26 November only.

### Calendar blackout

`MACRO_EVENT_BLACKOUT` blocks new entries for affected assets around critical scheduled events. `FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` and `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES` each default to 5 minutes. `Holiday` and `Non-Economic` are non-critical. The calendar timer refreshes the structured weekly feed at startup and every 15 minutes, replacing `~/.local/share/forex-ai/market-calendar.json` atomically only after validation. The snapshot expires after 45 minutes and is independent of account changes. Missing, invalid, stale, unsupported-symbol or unverified coverage blocks ENTRY; a covered interval with no events is not an error. The current source only serves its current week: coverage is not assumed across that week boundary. The optional `~/.config/forex-ai/calendar.env` holds the two window settings for the calendar service only. Keep the last valid snapshot after a failed fetch; never use a model to extend coverage. Close, reconcile, watchdog and SHADOW are unaffected.

| Calendar currency | Affected canonical assets |
|---|---|
| `USD` or `ALL` | `XAUUSD`, `EURUSD`, `BTCUSD` |
| `EUR` | `EURUSD` |
| `XAU` | `XAUUSD` |
| `BTC` | `BTCUSD` |
| Non-relevant currency (e.g. `AUD`) | `[]` |

## Steward Agent v1

Candidate selection uses a common 0–100 scale for strategy scores (input 0–1) and fallback confluence (input 0–100); missing scores are neutral. The base is `50 + (normalized_quality − 50) / 5`. Two distinct strategy types with eligible candidates on the same symbol and side add 3 points. For opposing candidates that could each win the same scan on a symbol with no existing broker exposure, a gap of at most 5 points yields `CONFLICT_STAND_ASIDE`. Exact score ties favor the longer decision timeframe. The worker dispatches using the persisted admission score; expiry still gates eligibility. Legacy approvals without scores retain their fallback order. Selection does not preempt existing exposure or reorder the sequential reservation of separate symbols.

`FOREX_AI_STEWARD_MODE=SHADOW_ONLY` records advice without applying it. Opt-in `RANKING_ACTIVE` adjusts the score by at most ±15 based on net expectancy in R over the latest 10 distinct outcomes within 30 days, requiring at least 5 samples. The durable Owner Steward config is fail-safe `SHADOW` by default; durable `ACTIVE` is permitted only with the pre-existing explicit deployment ceiling `FOREX_AI_STEWARD_MODE=RANKING_ACTIVE`, an authenticated Owner preview/CAS/apply record for the exact revision, a matching scanner ACK for that revision, and sufficient matured scoped real broker-reconciled outcome evidence. Forged/unverified files, missing ceiling, ACK mismatch, stale revision or insufficient evidence fail closed to `SHADOW_ONLY` and fence active advice; switching to `SHADOW` fences old active advice immediately including late receipts. Broker-reconciled outcomes carry 1.5× weight and replace the simulated outcome for the same candidate when both are available. Evidence is scoped by account, instrument, instance and strategy configuration; the current regime/session is used when it has enough samples, otherwise the full instrument scope is used.

Four consecutive loss-making stop-outs or negative expectancy over the latest ten outcomes put the instance in the cold-streak pool. The oldest qualifying streaks receive `STEWARD_SHADOW_DEMOTION:COLD_STREAK` up to 25% of matching active TRADE instances, rounded down (zero for three or fewer). The worker checks the directive again before sending a pending entry. Recovery needs five new resolved SHADOW outcomes from signals generated since the streak was detected, with positive net expectancy. Fresh directives expire after six hours; they do not change Owner-selected run mode or grant ENTRY. SHADOW tracking and reduce-only operations continue.

`counterfactuals_v1` scores each evaluated intervention using its shadow outcome: a missed gain incurs a −2× penalty, while an avoided loss earns its magnitude. Two consecutive runs with a negative net score across the latest 20 evaluated interventions (at least five required) automatically fall back to effective `SHADOW_ONLY`.

## Installation, dependency and deployment boundaries

The supported reproducible dependency inputs are `requirements.lock` for Linux and `requirements-windows-sandbox.lock` for Windows sandbox verification. The stale unused `uv.lock` and legacy UI tarball were retired from the product surface; regeneration must follow the supported hash-lock workflow rather than an unreviewed alternate dependency graph.

Standalone installation seeds environment/configuration paths consistently with its selected database. Existing operator configuration remains no-overwrite. Existing service units are backed up before atomic replacement. An installed UI/source tree is not deleted for an in-place change; changed content requires a new release directory and the coordinated quiescent cutover path.

Service templates and optional external research daemons do not establish host readiness. Check the actual runtime interpreter, permissions, credentials, service manager and broker capabilities on the target host. Same-UID local processes are inside the backend trust boundary. Cloud/tunnel TLS termination and dedicated OS identity separation must be verified as deployment controls, not inferred from unit tests or an audit actor label.

## Protected manual-position SL policy (Owner approval, 2026-11-21; F10 Manual only revision 2026-12-17)

The dedicated F10 watchdog is responsible only for manual positions (`magic=0` with no verified FX-AI strategy ownership); strategy-owned positions are out of scope. When either SL or TP is missing, protection handling applies **0.1-second (100 ms) grace after first confirmed detection** (Owner revision, 2026-11-21). This is the earliest eligibility time; it is not a promise that the broker receives or completes action within 100 ms.

**F10 Manual only (Owner approval, 2026-12-17):** After the grace, first try to attach the missing protective side while keeping any existing SL or TP. A missing SL is derived from the position's actual volume so its loss at SL is at most **50% of the applicable account risk-per-trade limit** in [Strategy Authority](STRATEGY_AUTHORITY.md); a missing TP is set at **2R**. Only when protection cannot be established does the watchdog use the existing close fallback, after a fresh recheck. Ambiguous sends must be reconciled before any retry or fallback action; never double dispatch. The watchdog rechecks the broker's current account, position identity, SL/TP and strategy ownership before sending. A broker ACK alone is never proof of a closed position or attached protection.

**Protected-position trailing (Owner approval, 2026-12-17):** When both SL and TP are present for protected manual BTCUSD or XAUUSD positions, an account- and ticket-bound manager stores the first *verified observed* entry-to-SL distance as the immutable reference risk `R`. The prior breakeven move at +0.5R and the prior fixed XAUUSD 1/2 USD and BTCUSD 50 USD offsets are removed. From +0.8R, the manager may tighten SL to trail the executable price by **0.15 × original `R`** (BUY below, SELL above). The manager never loosens or widens SL, never changes TP, and never invents original R for a position already at or beyond the +0.8R trailing threshold on first observation. Every modification requires current Demo-bound account fingerprint, broker ticket/position SL/TP readback and MT5 preflight; unresolved broker effects block retry until positive readback. Explicit broker-symbol matching excludes BTCUSDT. Legacy worker execution of an inconsistent, current-SL-based planner must not be enabled concurrently.

**Owner's refined group-timer contract (2026-11-21; F10 Manual only revision 2026-12-17):** The **FIRST observed manual position missing SL or TP starts group T0**. The timer is **T0 + 100 ms for the entire group**, NOT a distinct 100-ms grace for each ticket and NOT 100 ms after the last ticket opens. At T0+100 ms, re-read **all current broker positions** and process every then-unprotected manual position from that fresh readback (even one first seen at T0+90 ms or first present only at the deadline readback), attempting missing-side protection attachment first. If the initiating ticket gains full SL/TP or disappears, the original group T0 persists until the deadline. A newly discovered ticket never extends that group deadline. Ticket/account fingerprints and strategy ownership are revalidated on the fresh readback. Each ticket that cannot be protected enters the existing close fallback after that recheck; each close has an independent durable claim and broker order, and no broker confirmation for ticket A is required before attempting ticket B. The official MT5 Python `order_send` API has no atomic multi-ticket request or close. The isolated Node 152 implementation bounds concurrency to 8 independent MT5/RPyC clients, persists an account-bound close claim per ticket, runs fresh per-ticket preflight, never retries ambiguous sends and reconciles against positive broker deal history before any retry or fallback, with no double dispatch. **Protected or strategy-owned positions are never included in the close batch.** The previous 1,000 ms detection-to-adapter-attempt classifier remains diagnostic; the Owner has explicitly accepted higher measured latency and prioritizes 100-ms eligibility + group fan-out. No number inferred from adapter entry proves the actual broker `order_send` start time or successful fill.

**Deployment evidence is historical and limited to the isolated Node 152 Demo watchdog**, not FX-AI Full Stack release acceptance. The 2026-11-21 BTCUSDm BUY trailing example (under the prior offset policy) has positive broker SL update and subsequent stop-loss execution evidence in the private audit. On Node 152, a bounded three-position BTCUSDm Demo acceptance run returned **3/3 retcode=10009** and **3/3 durable CLOSED_VERIFIED**, with all three adapter close attempts starting within a **62.2-ms fan-out span**. Detection-to-adapter-attempt delays were 1,134.0–1,179.1 ms due to required readback/preflight, so this is **not** proof of dispatch within 100 ms. The 2026-12-17 F10 Manual only revision is a policy approval only: it does not establish implementation acceptance or authorize mode, auto-deploy or live-control changes. Full FX-AI stack acceptance and high-volume burst performance remain OPEN.

Canonical references: [MT5_ACCOUNT_DRIVEN_RUNTIME](MT5_ACCOUNT_DRIVEN_RUNTIME.md).
