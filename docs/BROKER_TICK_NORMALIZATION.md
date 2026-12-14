# Broker trade-tick alignment — single execution boundary

## Broker server-time offset (Owner decision 2026-11-28)

MT5 stamps ticks and bars in **broker server time**, while FX-AI evaluates,
journals and applies strategy session windows in **UTC**. Brokers that do not
run on GMT+0 previously produced `CLOCK_DRIFT_FUTURE_TICK` (e.g. The5ers
`FivePercentOnline-Real` is GMT+2, measured +7.200 s), and UTC session filters
would fire two hours early.

Set `FOREX_AI_BROKER_UTC_OFFSET_SECONDS` (owner-private env, e.g. `7200` for
GMT+2, `10800` for GMT+3) so `forex_ai.integration.adapters` converts tick
`time_msc` and bar `time` to UTC on ingest. `0` (default) keeps the historical
UTC-server assumption. Invalid or out-of-range values fail closed to `0`.
Strategy packages and their evidence remain unchanged; only the ingest clock is
normalized.

Historical release status (2026-11-18): published in `v0.2.4` and **installed on the Linux production host on 2026-11-18**.
The release identity is verified; account-bound broker `trade_tick_size`,
`order_check` and fill behavior still require separate real-broker evidence.

## Evidence behind the repair

Read-only production database query found the **40 most
recent risk-decision records** were rejected with
`PRICE_TICK_ALIGNMENT`. These are **risk decision rows**, not necessarily
40 independent strategy opportunities/orders. XAUUSDc candidates from
`range_liquidity_trap` and `supertrend_stochastic` carried valid strategy
risk budgets of 2%, while raw fractional SL/TP values had many decimals.
For example, SELL raw SL `3874.322657142857` and target
`3822.906685714286` (equity-relative budget `38.48` units).
No conclusion about trading profitability follows from this rejection.

## Contract

1. Every strategy Candidate JSON remains **immutable** and is persisted
   for independent **Signal Shadow** tracking before Risk Engine. Source
   entry, SL and TP are never silently rewritten by the adapter.
2. Exactly one broker normalization boundary runs inside
   `BrokerAwareRiskEngine.evaluate`, backed by the pure helper in
   `src/forex_ai/risk/price_normalization.py`.
   It uses the active `SymbolContract.trade_tick_size` obtained from
   broker symbol metadata, **not** `digits` or display precision.
   `SymbolContract.point` remains separate and is used to interpret
   broker stop/freeze/slippage *point* distances.
3. **TRADE fails closed** with `BROKER_TRADE_TICK_SIZE_UNAVAILABLE` if
   the real broker trade-tick size is missing. Observation and research
   can use `point` as an explicitly labeled fallback, not as broker
   executable truth.
4. Conservative, deterministic Decimal rounding:
   - BUY executable/risk entry rounds **up** (adverse); SELL entry **down**.
   - BUY protective SL rounds **down** (outward); SELL SL **up**.
   - BUY target TP rounds **down** (inward); SELL TP **up**.
   - If SL/entry/TP geometry collapses, stop/freeze is invalid, market
     data is stale or other broker fences fail, Risk Engine still rejects.
5. After normalization, the engine recomputes **risk distance**, **RR**,
   allowable **volume**, required margin and actual projected account
   loss using the **broker** profit/margin calculators. Financial admission and minimum-lot floor follow [Strategy Authority](STRATEGY_AUTHORITY.md#compound-sizing-and-broker-minimum-lot); nominal budget differs from actual exposure. For
   fixed-lot strategies, allow a **small price-grid execution tolerance**
   governed by `RiskProfile.max_price_rounding_risk_increase_pct`
   (default **1% of the original planned monetary loss**, not 1
   percentage point of Equity; configurable 0–5). Persist original,
   normalized loss and relative increase. If this allowance is exceeded,
   return `NORMALIZED_FIXED_VOLUME_RISK_INCREASE`. Never silently alter risk or lot: approved minimum-lot exception is recorded and checked against hard limits. Price-rounding tolerance is separate.
6. `BrokerRiskResult.price_normalization` is serialized into
   `risk_decisions_v1.payload_json`: original and adjusted prices,
   broker tick and point sizes, RR before/after and broker contract
   fingerprint. **Candidate JSON remains untouched**. Owner Execution
   Workflow exposes validated public SL/TP adjustments as `BROKER GRID`,
   not as a false broker send or a Shadow win.
7. The MT5 execution request builder retains its independent broker-grid
   validation and all existing execution fences. Approving the risk
   snapshot is not broker `order_check` success and is never a guarantee
   that a real order will fill. At known-unsent dispatch, reprice the approved lot and retain original R; increased loss/margin may be atomically allocated only with verified current shared hard-cap headroom, as defined in [Strategy Authority](STRATEGY_AUTHORITY.md#account-native-exposure-and-known-unsent-allocation). No general rounding or budget exemption.

## Example — synthetic contract, not asserted live tick-size

For the observed SELL `XAUUSDc` strategy geometry, when a *test*
broker contract reports `trade_tick_size=0.01` and `point=0.001`:

- Executable market entry at raw bid `3857.184` → `3857.18`.
- Protective SL `3874.322657142857` → `3874.33` (conservative).
- Target `3822.906685714286` → `3822.91` (conservative).
- Actual risk is revalued at normalized entry/SL with current equity
  and `order_calc_profit`; lots are rounded down by the broker
  `volume_step` against the effective Owner-selected sizing target (2% in this historical example), subject to actual broker floor and hard caps.

The actual `XAUUSDc` tick-size on the target production host must be read from the broker
contract before any production acceptance; no rate, step or win rate
should be inferred from this synthetic example.

## Source and acceptance checks

- `src/forex_ai/integration/adapters.py` — raw strategy geometry preserved.
- `src/forex_ai/risk/price_normalization.py` — single Decimal grid policy.
- `src/forex_ai/risk/broker_engine.py` — normalization, budget recalculation,
  fail-closed missing trade step and rejection reasons, auditable evidence.
- `src/forex_ai/dashboard/execution_workflow.py` +
  `dashboard/ui/src/ExecutionWorkflow.tsx` — safe public adjustment display.
- `tests/test_broker_tick_normalization_20261117.py` — real recorded
  strategy price examples against synthetic dynamic broker contracts,
  `point != trade_tick_size`, fixed-lot risk increase, minimum lot,
  geometry collapse, missing trade tick, immutable journal and dry-run
  MT5 order request build. No `order_send`.
- Updated legacy tests verify strategy geometry is preserved *before*
  risk and the independent execution builder still rejects bad requests.
- The `v0.2.4` release Linux, Windows and frontend CI gates passed, and
  the sealed release is installed on the Linux production host. Independent actual broker
  contract, `order_check` and fill acceptance remain **OPEN**; no order
  or trade-mode action is authorized by this documentation check.

## Production safety

The operator installed the sealed `v0.2.4` bundle on 2026-11-18; Core,
Owner, Monitor and managed-venv aliases agree with the installed release
seal. See the [deployment and follow-up receipts](../STATUS.md).
Installation does **not** prove a broker `order_check`, a successful fill
or elimination of all `PRICE_TICK_ALIGNMENT` rejections; historical rejected
Candidates were not re-sent by this documentation review. Further cutovers
require a separate authorized release/recovery plan and actual broker-contract
evidence. No ARM, service, DB or broker state was changed for this review.

Canonical references: [STRATEGY_AUTHORITY](STRATEGY_AUTHORITY.md) · [MT5_ACCOUNT_DRIVEN_RUNTIME](MT5_ACCOUNT_DRIVEN_RUNTIME.md).
