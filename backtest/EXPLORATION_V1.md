# Exploration V1

Classification: RESEARCH TOOL / HISTORICAL PROFILE. Legacy V1 four-week EURUSD/XAUUSD research profile. This is not the production evaluator inventory or current live configuration.

Commands below can write artifacts or contact MT5; they require separately approved isolated writable scope and are not executed by documentation reconciliation. Original metrics/IDs are retained, not newly verified. Research-only does not mean filesystem-read-only. No report promotes a strategy or enables execution. See [research protocol](../docs/BACKTEST_PROTOCOL.md) and [status](../STATUS.md).


`exploration_v1` is a research-only strategy layer for controlled signal exploration. It deliberately broadens strategy admission while leaving account safety, broker risk, execution arming, idempotency, reconciliation, margin, spread/slippage, loss limits, and broker preflight unchanged.

It is not registered in the production scanner.

## Trend exploration

Identity requirement: there must be a directional higher-timeframe thesis without direct H4/H1 conflict.

- Tier A: production Trend Pullback V1 conditions pass.
- Tier B: H4-led directional thesis with M15 continuation and at least pullback or reclaim evidence, even when one production confirmation is missing.
- Tier C: non-conflicting directional thesis, M15 continuation, and price still within the configured EMA20 probe distance.

Each candidate records the original failed gates plus continuous evidence such as ATR-normalized EMA slopes/separation, distance to EMA20, pullback depth, reclaim strength, candle body, and spread.

## Breakout exploration

Identity requirement: the M15 close must actually break the previous 20-bar range. This is intentionally kept hard so the family remains a breakout strategy.

Expansion, efficiency/trend alignment, extension, and cost are converted to evidence/confirmation fields instead of mandatory strategy rejection gates.

- Tier A: all four production confirmations pass.
- Tier B: at least two confirmations pass.
- Tier C: a real range break exists but fewer than two confirmations pass.

## Outcome journal

`backtest/run_exploration_v1.py` evaluates frozen datasets and writes JSONL + CSV records. Every candidate includes:

- cohort tier and failed production gates;
- feature vector at decision time;
- setup-cluster ordinal;
- 15/30/45/60/90/120-minute mark-to-market R;
- MFE and MAE in R;
- first TP/SL touch, with same-bar TP+SL reported as `AMBIGUOUS` rather than guessed.

Primary cohort summaries use only the first candidate in each same-side 30-minute setup cluster to avoid candidate inflation. All candidate-level records remain available for feature research.

## Boundary

No exploration result automatically changes production thresholds. Promotion requires a separately reviewed strategy definition and fresh OOS/DEMO evidence.
