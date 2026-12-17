# FX-AI Signal Shadow — Counterfactual tracking vs broker execution

Historical release status (2026-11-18): shipped in `v0.2.4` and installed on the Linux production host on 2026-11-18.
In `v0.2.13` (commit `e7d0c21`, Owner order 2026-11-19) the SIGNAL SHADOW
panel and the `signal_shadow` projection field were removed from the UI and
the Execution Workflow API; the earlier Panel 07 hide-the-block hotfix is
superseded by that removal. The underlying `missed_setups_v1` journal and
missed-quote replay worker are untouched.
The **dashboard projection** is read-only; the separate missed-quote replay
worker durably persists replay cursors and simulated outcomes to its journal.
Neither component authorizes ARM, DISARM or broker order sending.

## Contract

### Package-owned virtual exits

The Long Breakout breakeven and VWAP Pullback Partial TIME60 planners produce simulated outcomes only. The VolSqueeze ATR trailing helper is experimental and not wired to either Shadow or broker execution. Shadow PnL and exit counts are separate from broker-realized PnL. Broker SL/TP and the separate manual-position protection path are unaffected.

The verified plugin may expose `plan_position_exit`. The quote worker binds it to the candidate's original package pin, version, configuration fingerprint, instrument and timeframe. A missing or replaced pin makes that simulation unavailable. Unmanaged historical candidates are not retrofitted. The stored original stop remains the denominator for R even after protection moves.

- Long Breakout proposes the simulated fill price as the new stop once executable profit reaches half the original stop distance. The stop can only tighten. A gap or costs can still produce a net loss.
- VWAP Pullback Partial proposes an exit on the first eligible quote at or after 60 minutes from the simulated fill. SL and TP take precedence. Entry expiry is not a holding deadline.
- The independent signal replay requires ordered quotes for managed candidates. Execution SHADOW uses closed bars: evaluate the existing stop and target first, then the planner at bar close. A new stop applies from the following bar. Its stop state and replay watermark commit together. `CLOSED_BE` denotes a stop at the simulated entry price and `CLOSED_TIME` denotes a timed exit. Neither label proves a net win.

These callbacks act only on virtual positions. They do not send orders or modify broker protection.

**Stale SHADOW scopes are inventory-only.** When a strategy pin/config fingerprint or decision timeframe changes, existing `OPEN` virtual rows bound to the replaced scope stay `OPEN`: scans never automatically close them, reassign them to the new scope, or write `CLOSED_PIN_CHANGED`. Scan-time reconciliation records one idempotent read-only `SHADOW_STALE_SCOPE_INVENTORY` audit event per account/scope/candidate and `/api/strategies` exposes the same account-scoped list as `stale_shadow_inventory` (`INVENTORY_ONLY_NO_CLOSE_OR_REASSIGN`), visible in the Strategy Controls cockpit. Stale `OPEN` rows do not enter closed counts, win rate, net PnL or slot/risk calculations. Legacy historical `CLOSED_PIN_CHANGED` rows remain readable for statistics compatibility.

For obsolete rows that must reach a deterministic explicit terminal reason (`CLOSED_PIN_CHANGED`), use only the offline operator helper `scripts/migrate_shadow_scopes.py` (module `forex_ai.strategy.v3.shadow_scope_migration`). It has no dashboard endpoint and is never called by scans, workers or the dashboard. Default invocation is read-only preview; `--apply --plan-fingerprint <hash>` requires the exact preview plan. Both phases require exact account fingerprint, instance ID, old config fingerprint and reviewed row IDs, re-read the current strategy config to confirm the old scope is genuinely superseded, and require every reviewed row to still be `OPEN` with no closed/PnL fields. Apply revalidates the plan inside one `BEGIN IMMEDIATE` transaction, updates only those exact reviewed rows to `CLOSED_PIN_CHANGED` with `closed_at_utc` and NULL price/gross/net PnL, rejects stale plans (row or config drift) without partial writes, and writes one `SHADOW_SCOPE_MIGRATION_APPLIED` audit event with `reason=OPERATOR_SUPERSEDED_SCOPE_MIGRATION`, row count, reviewed IDs, scope IDs and `plan_fingerprint`. It never reassigns positions or alters broker/risk state. Win rate uses directional outcomes only, `(TP / (TP + SL + GAP))`; virtual-only collected PnL remains labeled and is never mixed with broker PnL.

**Owner decision 2026-11-25:** New instances start SHADOW at first actual worker ACK. Active acknowledged strategies continue independent SHADOW history even in TRADE, account DISARM, package entry ineligibility or financial admission block. Explicit PAUSE/REMOVE/RETIRE stop new evaluation under Strategy Protocol; existing virtual and broker exposure retain guarded management. SHADOW is the complete candidate population for strategy ranking, not only rejected/unexecuted candidates.

Every broker-traded candidate remains represented in SHADOW, linked by candidate ID and originating strategy/version/instance/profile. Keep simulated result and actual broker execution/outcome distinct; do not count an actual fill as a second simulated trade. Rank on consistently comparable simulated evidence (same declared policy/cost/period), without inventing results for missing replay. Trade history only actual broker execution/deal evidence; ACK/intent is not a fill. Existing source has separate signal/execution-shadow journals; complete comparable TRADE-mode simulation and ranking remain acceptance gates.

**Ranking scope and instance view (source, 2026-11-26):** `strategy-ranking.json` supports `history_scope` — `SESSION` (default: from the latest Owner `SESSION_RESET`; all retained when no reset exists), `ALL_RETAINED`, or `WINDOW` (legacy `window_seconds`, 24h by default). The API returns `effective_start_at` and per-instance `instances[]` in addition to strategy-type aggregates. The UI derives its scope label from the payload. When account identity is unavailable it shows `UNAVAILABLE`/`ENTRIES UNAVAILABLE`, not a fabricated zero. The card's `shadow entries` count (`shadow_signals`) counts eligible signals, not simulated fills; `shadow_orders` is separate. The single `VIRTUAL PnL` display excludes broker outcomes. Full-history ranking needs an index/perf acceptance; current focused tests cover >24h retention, reset vs all-retained and two instances of one type.


### Source status versus complete coverage (2026-11-26)

Candidate signal tracking and the existing simulator are separate from broker execution. Current source still has mode-specific virtual simulation paths; it does not establish universal independent comparable virtual fills for every TRADE candidate. `research/profile_export.py` and `research/shadow_comparison.py` are helpers, not end-to-end worker/export/ranking integration. Keep complete-population requirement open; preserve actual broker Trade history and do not synthesize missing virtual outcomes or infer economic qualification.

1. **Candidate creation is a durable fact.** `DecisionOrchestrator.scan` writes
   `candidate_decisions`, an advisory queue entry and an independent
   `missed_setups_v1` signal-shadow record **before** execution-risk assessment.
   Risk rejection, Portfolio admission, or mode TRADE / SHADOW / OBSERVE must
   not delete or prevent signal follow-up.
2. **Signal Shadow (`missed_setups_v1`)** models whether the *strategy-supplied*
   entry could be filled against later broker bid/ask, whether TP/SL was hit,
   expiry or an ambiguous data gap. Prices that fail `PRICE_TICK_ALIGNMENT`
   are still usable to **study the strategy hypothesis**, but are not called
   executable broker orders.
3. **Execution Shadow (`shadow_simulated_trades_v1`)** is separate: it requires
   broker-aware sizing and executable risk approval, and must not silently
   manufacture a volume or trade when this is impossible. For a frozen strategy
   reduction plan, new virtual fills retain threshold price and broker-grid lot
   per step; completed steps survive replay and restart. On a bar that touches
   both SL and a pending threshold, SL wins because OHLC does not establish
   the touch order. Gross PnL sums the completed reductions and final residual;
   this does not verify broker fills or net costs. Existing virtual trades are
   not backfilled with a plan. Signal Shadow is not a partial-exit simulator.
   The two tables must never be summed as if they were the same trades.
4. **PnL provenance:** price-only `realized_r` is not broker net profit. The
   Execution Workflow only exposes net PnL when the tracker has both broker
   fill sizing evidence and `exit_conversion_basis=BROKER_AT_EXIT`.
   Legacy estimated fixed-lot net PnL remains in the journal as historic
   research evidence; it is **not** labeled as broker-verified performance.
5. **Never manufacture a win:** `WAITING_ENTRY`, `OPEN_SIMULATED`,
   `EXPIRED_UNFILLED`, `DATA_PENDING`, `AMBIGUOUS` and missing price history
   cannot be counted as proven winning or losing fills. A signal's hypothetical
   TP/SL is displayed independently of ARM and of an actual order send.

## Calendar and Steward evidence

`MACRO_EVENT_BLACKOUT` suppresses new live entries while SHADOW and `missed_setups_v1` continue. For Steward, distinguish the `STEWARD_ADVISORY_DECISION` snapshot from an applied `STEWARD_INTERVENTION`; `STEWARD_SHADOW_DEMOTION` explains why a candidate was tracked in SHADOW. A demotion is not a broker rejection.

For evaluated interventions, `counterfactuals_v1` scores a missed winner at **-2x** its positive SHADOW return in R; an avoided loss earns its magnitude. Two consecutive negative evaluations (at least five scored interventions, up to the latest 20) set effective mode to `SHADOW_ONLY` with reason `COUNTERFACTUAL_PENALTY_AUTO_FALLBACK`. Compare effective and configured mode before interpreting a missing intervention. See [Strategy controls](STRATEGY_CONTROLS.md) for the calendar settings, quota and lesson lifetime.

## Repair mechanics

- `src/forex_ai/runtime/quote_replay.py`: when there is no durable cursor,
  seed the earliest current-policy active Candidate rather than `now-2s`.
  Replay only bounded 5-minute windows, four windows/cycle by default, with
  a 6-hour lookback cap. Before skipping older tick history, mark affected
  setups `AMBIGUOUS` (`REPLAY_LOOKBACK_CLAMP`), including positions already
  open that could have exited in the missing interval. If MT5 tick history
  reports more than 4,000 ticks, recursively split the retained interval to
  reconstruct its chronological sequence. If an
  individual millisecond still overflows, mark affected signals `AMBIGUOUS`
  and advance past that exact gap without manufacturing a result; later
  Candidates still replay normally. Malformed/unavailable history is retried
  without advancing the cursor. Never treat the newest 4,000 as all ticks.
  Candidate updates and durable cursors are idempotent; restart replays
  uncommitted quotes safely. A late-persisted Candidate that predates an
  already-advanced cursor triggers one durable, atomic rewind keyed by
  Candidate ID and policy; it is not skipped or replayed indefinitely.
  Default worker is read-only toward MT5 orders.
- `scripts/run_missed_quote_worker.py`: verifies the active broker account
  identity against the existing Owner binding before any historical replay
  or financial valuation. Account switches fail closed; no cross-account
  signal outcomes are inferred.
- `scripts/first_install.py`: fixes the bad alias path emitted for **legacy
  flat installs**. An old flat install uses the existing external alias
  `<operator-home>/forex-ai/current`; a release-layout install uses
  `<operator-home>/apps/forex-ai/current`. Generated `WorkingDirectory`
  and script path now refer to the **same** actual alias. This source
  change alone did not fix the installed units. The operator's v0.2.4
  deployment on 2026-11-18 restored their valid WorkingDirectories.
- `src/forex_ai/dashboard/signal_shadow.py`: read-only broker replay
  heartbeat/cursor state (`read_shadow_replay_health`,
  `read_candidate_advisory_worker_health`). `src/forex_ai/dashboard/execution_workflow.py`
  exposes `shadow_replay` health for each Candidate and the latest workflow.
  The Candidate-to-Shadow projection (`read_candidate_signal_shadow`) and the
  `signal_shadow` API field were removed in `v0.2.13` (commit `e7d0c21`).
  Removal is presentation + projection only: the `missed_setups_v1` journal,
  the missed-quote worker and the counterfactual outcomes are untouched;
  removing the display is not cancellation of tracking or outcome proof.
- `scripts/check_shadow_worker.py`: operator-safe read-only unit/journal
  audit. It checks `WorkingDirectory`, worker script and Python existence;
  missed worker heartbeat, cursor count and unresolved Candidate status.
  **No systemctl, no secrets, no MT5, no journal writes.**

Example source-tree diagnostic using an isolated venv with project installed:

    python -B scripts/check_shadow_worker.py --home /home/<operator>

The status `UNIT_INVALID` is not permission to restart anything. Fixing an
already installed unit, enabling a service or replaying the actual broker
history on a live host requires **separate Owner-approved maintenance**.

## Evidence and acceptance

Historical **pre-deployment** production host snapshot (2026-11-17):
- `candidate_decisions=12`, `missed_setups_v1=12`, all `WAITING_ENTRY`.
- `missed_broker_cursors_v1=0`, missed worker heartbeat absent.
- Existing unit has `WorkingDirectory=/home/<service-user>/apps/current`, missing.
  Script/Python paths exist, so this is a wrong working directory, not
  missing strategy opportunities.
- At the time of that snapshot, Signal Shadow counterfactuals had no confirmed
  TP/SL outcomes. This is historical evidence, not today's worker health.

### Post-deployment read-only observation — 2026-11-18, 09:13 ICT

- `forex-ai-d3-observation.service` and `forex-ai-missed-quotes.service`:
  **active/running** via the host systemd user bus, with valid versioned
  v0.2.4 WorkingDirectories and fresh journal heartbeats.
- `missed_broker_cursors_v1` now has **one symbol**, confirming replay
  cursor progress from the previous zero-cursor state.
- `candidate_decisions=29`, `missed_setups_v1=29`; all 29 remained
  `WAITING_ENTRY`. `candidate_advisory_v1` had 18 `COMPLETED` and 11
  `UNAVAILABLE`, but `advisories_v1=0`. No Shadow TP/SL outcome or
  AI confidence score should be inferred from these totals.
- Journal quick-check passed; latest safety snapshot was reconciled.
  No order, journal write, service restart or ARM change was performed
  during this documentation verification.
- Five private Mei-Quant-LAB evaluators and their separate three-month
  SHADOW cohort remain **outside the accepted scope** of this worker recovery.

Source regression:
- `tests/test_shadow_independent_replay_20261117.py`
- `tests/test_signal_shadow_projection_20261117.py`
- `tests/test_observation_health.py`
- `tests/test_execution_workflow.py`
- `dashboard/ui/tests/execution-workflow-render.test.mjs`

**Open gates after deployment:** broker-backed replay on an *isolated staging
copy* using complete real tick history; real price/cost provenance, completed
entry/TP/SL/expiry outcomes beyond the current `WAITING_ENTRY` cohort,
and independent Linux/Windows clean-install acceptance. Systemd user-bus
service/heartbeat verification is now complete for D3 and missed workers;
this does **not** establish validated PnL or five-LAB acceptance.

Canonical references: [STRATEGY_AUTHORITY](STRATEGY_AUTHORITY.md).
