# MT5 account, symbol and equity boundaries

Classification: CANONICAL ACCOUNT DATA CONTRACT. [Strategy Authority](STRATEGY_AUTHORITY.md) governs Owner-controlled FX-AI sizing/risk for all strategies. Account identity, native currency and broker constraints are technical facts, not a second authority.

## Explicit Account Binding & Verification
The connected MT5 terminal selects the active account. Explicit persistent binding protects `(server, login, currency)` against drift or silent reconnection.
- Use `scripts/bind_account.py` to inspect and bind the active account.
- Binding never automatically enables execution or arms the system.
- Verify persisted account binding using `risk/account_guard.py` in the actual service context. Do not infer binding from a journal row alone.

## Validated Symbol Mapping & Contract Metadata
The system enforces strict account-scoped symbol mappings via `FOREX_AI_SYMBOL_MAP`:
- Ambiguous suffixes (e.g. `XAUUSDm` vs `XAUUSDc` vs `XAUUSD`) must be explicitly declared per account.
- `BTCUSDT` is never silently substituted for `BTCUSD`.
- Contract metadata validation (`src/forex_ai/mt5/symbols.py`) verifies:
  - `trade_contract_size > 0`
  - `digits >= 0` and `point > 0`
  - Volume constraints (`volume_min > 0`, `volume_step > 0`, `volume_max >= volume_min`)
  - `trade_mode != 0` (symbol must be tradeable)
- SHA-256 contract fingerprinting detects contract specification changes and invalidates stale caches.

## Once-Only Native V0 Baseline (Zero Configured Fallback)
- **Single Source of Truth:** Capital Level-0 baseline (V0) is anchored **once only** from audited first-equity in SQLite (`record_initial_baseline_if_absent`).
- **No Configured Capital Rescue:** The legacy fallback to configured capital (`RISK_PROFILE`) has been completely removed. The files previously cited here (`live_account.py`, `broker_engine.py`, `missed_broker_sizing.py` under `mt5/`) no longer exist — the broker engine now lives at `src/forex_ai/risk/broker_engine.py` and the once-only baseline is recorded by `record_initial_baseline_if_absent` in `src/forex_ai/runtime/level_reset.py`. No `RISK_PROFILE` configured-capital fallback remains anywhere in `src/` (only `RISK_PROFILE_*` guard reason codes). If no audited baseline exists, the system returns `(None, "UNAVAILABLE")` and denies sizing/execution.
- **Cent Account (USC) Parity:** Native USC remains USC; equity is never divided by 100 automatically.
- **Cockpit Display:** The frontend UI formats `BASE` to exact 2 decimal places (`cash(baseV0)`).

## Cashflow-adjusted account HWM and provenance

Current source (`risk/account_hwm.py`, `runtime/risk_context.py`, `runtime/observer.py`, `runtime/cashflow_drawdown.py`) keeps an account-scoped persistent high-water mark. Checkpoint advancement requires contiguous same-account deal history coverage and reconciled balance. Repeated snapshots must not consume deposits/withdrawals twice; tolerated history lag can project reconciled HWM without advancing the checkpoint. Out-of-order/conflicting snapshots or unreconciled history prevent advancement. Week rollover does not reset persistent HWM. Equity age derives from actual capture time, including fresh sync latency.

`VERIFIED_SINCE_CHECKPOINT` means coverage since a verified anchor, not verified lifetime maximum from inception. Historical backfill, installed migration/observer recovery remain open. Every risk decision receipt records the `lifetime_hwm_status` behind its drawdown gate, the observer writes an `hwm_provenance` event when that class changes, and `/api/portfolio-compliance` exposes the same status without treating a missing checkpoint as zero drawdown. Per-instance closed-position loss streak is unavailable until attributable complete trade history exists; Allow De-risk must not assume zero. Level V0, account equity, cashflow-adjusted HWM and virtual allocated instance capital are different quantities.

Closed-position PnL proof in `risk/closed_position_pnl.py` binds the dispatch receipt, opening deals, actual filled/closed volume and explicit costs to one account. A partial remainder needs terminal order evidence keyed by `(login, server, currency, ticket)`; legacy ticket-only rows do not qualify. Scanner and fresh dispatch journal the history window actually queried at the broker; a fractional capture requires coverage through the following whole second, not a rounded-up label on an older fetch. Streaks and allocated virtual capital consume instance-history proof; missing attribution or historic coverage remains unavailable. This is not historical backfill or installed acceptance.

Reconciliation heartbeats carry account fingerprint/currency/capture, mapping and explicit position/pending counts (including zero). Portfolio LIVE additionally requires complete, current priced exposure and the account-scoped reservation ledger; unmatched broker exposure remains additive. Owner financial projection requires the current bound account and a fresh same-account symbol mapping; historical journal rows alone are insufficient. Missing evidence returns UNAVAILABLE rather than a fabricated account/budget.

## Strategy financial policy versus broker validity
Financial sizing/limits and minimum-lot behavior follow [Strategy Authority](STRATEGY_AUTHORITY.md). Broker step/minimum/stops, native loss and margin are execution facts; record actual exposure, reject invalid requests without rewriting geometry. Existing source may differ. See [sizing](COMPOUND_SIZING_GUIDE.md) and [operator manual](OPERATOR_USER_MANUAL.md).
