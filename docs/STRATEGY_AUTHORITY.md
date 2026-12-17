# Strategy capital, risk and execution authority

Classification: CANONICAL PRODUCT AUTHORITY CONTRACT. Owner decision 2026-11-25, SSOT-01 and SSOT-02. Approved target policy; implementation, migration and production acceptance remain separate. This supersedes prior strategy-owned finance and LAB absolute-financial-authority rules (including the LAB count-only exception). Earlier KB and dated evidence remain historical, not active product authority.

## Owner decision

FX-AI is the single Owner-controlled capital and risk management authority for **every strategy**, Built-in and LAB/external. LAB registers its research baseline and evidence, not a financial exemption.

| Layer | Owns | Boundary |
|---|---|---|
| Strategy Package | Instrument/decision TF, indicators, signal, Entry, SL/TP geometry, exit and native management logic, original typed defaults/evidence | No direct broker sends, control or financial-limit bypass |
| Mei-Quant-LAB | Research/optimization, frozen artifact/preset, default risk/trade and DD/economic evidence, certification | No live financial authority, configuration or TRADE grant |
| Owner via FX-AI | Effective financial inputs per strategy and system-wide DD/day, daily/weekly loss, max simultaneous orders | No edit to indicators, signal conditions, SL/TP distances or exit logic through risk controls |
| FX-AI capital/execution | Typed financial resolver, compound sizing, broker-aware loss/volume, deterministic admission, atomic reservations, execution/reconciliation | No silent change of Alpha/geometry, preset, effective policy or ownership |

### Original Preset and Operating Profile

- Original Preset immutable, including optimized/default risk and sizing mode; keep historical observed MaxDD distinct from configured hard DD. Preserve source/preset/evidence identity.
- Operating Profile is a separate typed Owner-editable financial input set per instance (like EA Inputs). When the account's `Max Risk/Trade (%)` is set, it owns the percentage sizing target; legacy per-instance targets remain stored for compatibility but do not take precedence. Other supported per-instance controls and stricter limits remain applicable. Do not edit indicator/Entry/SL/TP/exit inputs; Alpha changes require a separately reviewed strategy artifact.
- Use existing Owner preview/CAS/durable update/applied revision/ACK, one effective-policy resolver, separate original preset/profile/effective config/risk decision fingerprints. Never silently resize, create a second financial authority, or replay stale approval. Changes apply to future eligible entries; preserve in-flight/UNKNOWN/open position lineage and existing protection. Do not reset DD/loss counters on a profile edit.
- Research evidence and certificate remain bound to original artifact/preset; changed operating risk does not inherit tested DD or performance. [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) owns controlled-use restrictions, identity and expiry; no self-issuance or bypass. Profile/certificate integration and migration require acceptance.

### Global limits

Owner decision 2026-11-28 (supersedes the broader limit surface described earlier in this file for live operation):

**FX-AI has exactly three financial risk controls:**

1. **Max risk per trade** (`profile.max_risk_per_trade_pct`): the Owner's account-equity budget for percentage-based sizing and upper loss limit. A stricter applicable limit can only reduce it.
2. **Max open trades** (`profile.max_active_orders`, with arbiter slot accounting).
3. **Drawdown per day / per week** (`profile.daily_loss_limit_pct`, `profile.weekly_loss_limit_pct`, evaluated as `realized_loss + floating_loss` from open broker positions per Owner update 2026-12-01).

**Owner decision AI-EXEC-02 (2026-12-14):** Account-wide total and correlated open-risk amounts no longer reject entries or reduce lots at scan, arbitration, reservation or fresh dispatch. Account `max_total_open_risk_pct`, `max_total_open_risk_amount` and `max_correlated_risk_pct` remain in configuration and fingerprints for compatibility and provide dashboard references only. Per-trade limits (including fixed lots), instance risk and order quotas, active and correlated order counts, and margin reserve (`min_margin_reserve_pct`) remain binding. Require complete priced exposure and fresh same-account evidence. Unresolved UNKNOWN retains capacity and blocks unsafe entry.

Rationale (Owner): per-trade risk bounds a single loss, order counts bound concurrency, and daily/weekly drawdown limits bound accumulated loss. A second account-wide cap on open risk would make sizing depend on which layer applies it.

Lifetime `max_drawdown_pct` applies when configured `< 100` or required by the fund rulebook. Execution market-safety checks (`max_spread_points`, `max_slippage_points`, `max_price_drift_pct`) apply uniformly to all strategies including `strategy_owned` (Owner update 2026-12-01), while `RR_TOO_LOW` and `COOLDOWN_ACTIVE` remain strategy-owned. Broker-side technical rejection, order_check, margin and stop-level validation remain execution prerequisites, not risk controls.

**Gold exit geometry (2026-12-16, supersedes the 2026-12-03 exemption).** Each XAUUSD package must produce `0 < abs(reference_entry - stop_loss) < 12` in quoted gold price units. This is a signal constraint, not an account risk percentage, broker fill guarantee or rule for EURUSD/BTCUSD. Preserve valid native geometry. For a wider stop, the strategy may use a nearer closed-bar swing beyond the spread and ATR buffer, recomputing TP from the new distance, original reward multiple and recent price span. If the setup requires its original invalidation or no valid swing fits, emit no setup. Do not clamp at 12. A revised package is not covered by an older LAB performance claim.

`MACRO_EVENT_BLACKOUT` is a deterministic, non-financial entry gate. The Steward Agent selects among candidates using `priority_delta` and may demote a candidate to SHADOW (`STEWARD_SHADOW_DEMOTION`, Max Block Quota ≤ 25%). Neither control can override any of the three financial authorities above.

Residual duty: publish the effective financial policy in one place (Owner profile + per-instance Operating Profile). Remove unused financial limits from shipped config or mark them `informational: true` in the UI and docs; code that reads them must not silently treat them as enforced limits.

The three controls must still be enforced fail-closed with actual account-native exposure and costs, atomic admission/reservation including in-flight/UNKNOWN capacity, and no silent de-risk or auto-close. On breach deny new risk, retain SHADOW, protection and reconciliation. Do not infer auto-close/cancel, reset/rearm or authority to edit live state.

## Compound sizing and broker minimum lot

**SSOT-02:** prefer compound sizing. Always use the actual broker minimum lot as the floor when an otherwise eligible calculated volume is below it. Nominal risk/trade is a sizing target, not a guarantee of exact exposure on a discrete volume grid. The floor exception applies to every strategy, not just LAB. It never overrides configured hard account/instance limits, valid broker/margin/technical checks or entry authority. If actual minimum-lot exposure cannot pass those checks, deny ENTRY. Never change SL/TP to force eligibility. Read broker minimum/step/max, never hardcode 0.01. This interprets the Owner's "luôn luôn" consistently with the SSOT-01 system-wide breach rule.

1. Strategy supplies entry/SL/TP and management logic. When the Owner sets `Max Risk/Trade (%)`, percentage-based entries use current native equity × that percentage, independently of the preset or an older per-instance target. Leave 5% of the applicable monetary ceiling unused: the same 95% budget bounds sizing and fresh approval. Explicitly configured de-risk, stricter caps and remaining capacity can still reduce entry size. Fixed-lot orders retain their chosen volume and remain subject to the unbuffered hard cap. Legacy Level sizing applies when an explicit Owner percentage is unavailable; its bands live in `config/sizing-policy.json`.
2. Use broker profit calculator to determine actual loss per lot in native account money, with applicable costs/adverse execution allowance; do not multiply contract size and tick value twice. Raw volume = nominal budget / all-in loss per lot. Select valid volume grid at or below raw volume, broker minimum as floor if raw volume is smaller. Check actual max/step, stops, margin, tick geometry and approved limits.
3. Record `minimum_lot_applied` when the floor increases nominal exposure. Freeze nominal budget and true projected loss separately, with actual lot/cost/risk fraction and price-normalization evidence. Reserve true exposure and recheck at the known-unsent boundary. Actual losses can differ due to gaps/slippage/fees. Tick-grid tolerance follows [Broker Tick Normalization](BROKER_TICK_NORMALIZATION.md), not permission to rewrite strategy geometry.

Existing source modes `risk_budget`, `tiered_compound`, `fixed_lot` are compatibility facts, not separate financial authorities. Schema4 stores `operating_profiles` separately by instance, keeping the Original Preset immutable. `resolve_instance_capital_policy` is consumed by the production scanner, fresh revalidation and account-aware Owner projection. The old strategy-owned monetary exemption and nominal minimum-lot rejection are no longer the intended admission path; focused regressions cover corrected behavior. Full per-instance, fund, virtual-capital and adapter conformance remain open.

SuperNova compatibility: legacy `xau_sl_usd`/`xau_tp_usd` and `btc_sl_usd`/`btc_tp_usd` describe symbol-price offsets, not account-money targets. With 15 closed M15 bars, gold TP distance scales with ATR(14) times the preset reward ratio, bounded between the SL distance and twice the nominal TP and rounded down to ticks. Without enough history, the nominal distance applies. At SL 3 / TP 6, SELL XAUUSD 3799.165 uses 3802.165 / 3793.165 in USD and USC accounts alike. `account_units_per_usd` is legacy compatibility, not geometry authority.

### Fresh-risk audit evidence

`EXECUTION_STAGE_DECISION` with stage `fresh` describes pricing and intent
revalidation only. It distinguishes a priced decision from invalid or missing
repricing evidence; a pass is not a reservation or a broker send. Pricing amounts
use native account currency and distinguish the selected capital basis, quoted
prices, fixed lot, estimated fees, and the actual hard-cap check after any
applicable headroom. Multiple equally tight cap inputs are recorded as ties.
An omitted amount is unknown, not zero. Historical receipts are not backfilled.

Stage `fresh_reservation` records the subsequent reservation-promotion result
only. Its supplied current-capacity ceiling is separate from the engine's sizing
ceiling; an excess is present only when the atomic per-trade capacity check
actually rejects. Identity, stale capacity, and other failures do not imply
a cap breach. A reservation pass still is not authorization to bypass any
remaining check or evidence of SEND. Financial diagnostics are for the existing
journal and never include raw account identities or callback error text.

## Account-native exposure and known-unsent allocation

Use one account budget for broker positions and durable reservations. Current source combines priced positions/pending orders with PENDING, INFLIGHT and OPEN ledger rows within the existing SQLite transaction. Link only unique persisted account-scoped ticket + exact broker symbol + side evidence; retain max(reserved risk, observed linked loss sum), count extra broker entities, and charge unmatched manual/external/UNKNOWN exposure. Unknown correlation is conservative; missing/unpriced exposure is unavailable, not zero. Broker-held and unresolved journal margin may still be conservatively overcounted. Never release uncertain capacity without positive evidence.

At fresh dispatch, preserve the approved lot, original candidate geometry and provenance. The dispatch worker prices that lot directly, using fresh market data for market orders and the frozen limit price for pending limit orders. Within verified current hard-cap headroom, atomically allocate increased same-lot loss/margin before INFLIGHT. Retain the larger original allocation on favorable drift. Reject changed lot, stale/wrong-account/missing evidence or exhausted capacity. INFLIGHT replay cannot expand the reservation. Atomicity is SQLite over the current ledger plus a timestamped broker snapshot, not a broker-side allocation or fill guarantee.

## Related canonical contracts

- [Strategy Protocol](STRATEGY_PROTOCOL.md): scoped package identity, immutable original preset and lifecycle.
- [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection): ARM, TRADE and technical dispatch, existing protection.
- [Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md): reviewed pin and exact scope for all packages.
- [SHADOW Signal Tracking](SHADOW_SIGNAL_TRACKING.md): complete candidate population, independent simulations and broker-only Trade history.

- [MT5 Account-Driven Runtime](MT5_ACCOUNT_DRIVEN_RUNTIME.md): account-native cashflow/HWM evidence; [Strategy Controls](STRATEGY_CONTROLS.md): saved/config-ACK versus effective financial authority.

## Acceptance

Policy decided; implementation is partial, source-only. Focused scanner/reservation/dispatch, account HWM, minimum-lot, concurrent capacity and Owner CAS regressions exist. They do not establish complete account/instance/fund compliance, real per-instance loss streak or virtual capital, every adapter's parity, installed worker financial ACK, browser/installer or broker-forward acceptance. Integrate through the existing resolver/ledger, not another engine/DB/allocator. No release or live permission follows from a focused PASS.
