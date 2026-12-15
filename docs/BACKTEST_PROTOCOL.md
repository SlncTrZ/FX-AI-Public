# Research evidence and acceptance protocol

Classification: CURRENT SOURCE GUIDE. Reviewed against original v0.1.11 source (`e6c657ba2fce1051d3d9cde783c5b7020dffe10f`); not a deployed-runtime receipt.

## Required evidence

Every run identifies immutable source/diff, runner/config/strategy versions, dataset and manifest hashes, broker versus proxy instrument, timezone/calendar, event/available/received/known-at clocks, period-derived warm-up, train/validation/test boundaries and all selection history. A held-out window consumed by tuning is not fresh OOS. Unknown/ambiguous inputs or outcomes stay explicit; missing is not zero.

Replay uses executable bid/ask sides and declares spread, commission, swap/funding, slippage, stop-gap, lot/contract/currency, margin, order timing and same-bar ordering assumptions. Broker OHLC scenario fills are not broker deals. Double-touch ambiguity cannot be resolved opportunistically. Native currency and equity/balance/V0 are distinct. Reconcile gross/net fees once, preserve partial/reversal lineage, original R and uncertainty bounds.

## Portfolio and statistical scope

Use one causal event clock across assets, reservations/existing exposure and ENTRY/EXIT; preserve BTC weekend dates within declared windows rather than filtering by XAU session days. A sequential single-strategy sum is not account-wide floating-equity risk. Shuffling realized EXIT-date returns measures sequence sensitivity, not overlapping-portfolio causal tail risk. Report sample uncertainty, costs, sensitivity, drawdown definition and all rejected/abstained opportunities; no invented acceptance threshold.

### Comparing a replay with an operating account

First match the period, starting equity, account currency, instrument mapping,
package and applied instance revisions, controls, calendar, observation times
and broker costs. Reconcile actual fills, rejected signals and pending orders
by identity before changing one input at a time. Report unexecuted or
database-dependent strategies separately from zero-signal runs. For shared
capital, use one chronological admission queue; future exit times and
outcomes must not break entry ties. Show close-to-close and floating equity
drawdown separately. If the latter cannot be reconstructed, say so.

## Dataset boundaries

The legacy four-week V1 EURUSD/XAUUSD and eight-week scalping profiles are separate tool contracts, not a universal production history policy. Keep dataset, calendar and partition identities distinct. Selected/tuned periods are not fresh OOS. Campaign-specific empirical results are not part of this usage protocol.

## Execution and promotion

Run data acquisition/replay/tests only in a separately approved writable broker-inert scope with fake provider/broker, isolated config/journals, denied network and unexpected-call assertions. Acquisition can contact MT5; research scripts write artifacts. Their names do not make them read-only. Record real failures/skips, complete environment and exact output hashes. Independent review, prospective evidence and explicit Owner release/account approval are separate; no automatic strategy or ensemble promotion follows a ranking/report.

Current source provides profile-export/shadow-comparison helpers; runtime export and comparable replay remain unverified. Keep immutable Original Preset separate from Owner Operating Profile and effective account-risk fingerprints. A pinned package or focused regression is integrity/behavior evidence, not economic certification; see [Strategy Authority](STRATEGY_AUTHORITY.md) and [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md). [Backtest workspace](../backtest/README.md), [tool usage protocol](BACKTEST_PROTOCOL.md), [status](../STATUS.md).
