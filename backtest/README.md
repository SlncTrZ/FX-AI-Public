# Backtest workspace

Classification: RESEARCH TOOL / HISTORICAL PROFILE. Legacy V1 four-week EURUSD/XAUUSD research profile. This is not the production evaluator inventory or current live configuration.

The historical standard history60/four-week universe is a reproducibility profile, not sufficient warm-up for arbitrary EMA200 or a global asset/timeframe policy. Commands below can write artifacts or contact MT5; they require separately approved isolated writable scope and are not executed by documentation reconciliation. Original metrics/IDs are retained, not newly verified. Research-only does not mean filesystem-read-only. No report promotes a strategy or enables execution. See [research protocol](../docs/BACKTEST_PROTOCOL.md) and [status](../STATUS.md).



This directory contains source-controlled tooling for acquiring and replaying historical market data.

Generated datasets are not stored inside immutable release directories. Deployment creates a persistent runtime workspace at `$FOREX_AI_BACKTEST_ROOT` when set, otherwise `$FOREX_AI_RUNTIME_ROOT/backtest` (default `~/apps/forex-ai/backtest`).

## Fetch historical trading weeks

```bash
PYTHONPATH=src python backtest/fetch_previous_week.py
```

The default remains one completed Monday-Friday week for compatibility. Use `--weeks N` for a larger immutable range. On Saturday/Sunday the latest range ends with the Friday that just closed; on Monday-Friday it ends with the previous full Friday. Use `--week-start YYYY-MM-DD` to pin the first Monday.

The permanent backtest universe is `EURUSD XAUUSD` only. Data is requested from MT5 in small chunks and includes warm-up history before Monday for M15/H1/H4 indicators.

Output is written under `backtest/data/<first-monday>_<last-friday>/` and includes:

- raw broker OHLC/spread JSON for M15, H1 and H4;
- a frozen replay JSONL plus integrity manifest per symbol;
- `source_manifest.json` with date boundaries, symbol mapping, row counts and hashes.

Use `--overwrite` to intentionally rebuild an existing weekly dataset.

## Sensitivity / setup-lifecycle analysis

Run the frozen week through the V1 strategies with a one-position-per-symbol policy and a counterfactual one-trade-per-setup-cluster view:

```bash
PYTHONPATH=src python backtest/analyze_sensitivity.py \
  --dataset-root ~/apps/forex-ai/backtest/data/2026-08-31_2026-09-04 \
  --output ~/apps/forex-ai/backtest/data/2026-08-31_2026-09-04/sensitivity_report.json
```

The sensitivity tool is research-only and never changes live strategy parameters.

## Canonical 4-week standard

Forex-AI standardizes strategy comparison on four complete trading weeks. See `STANDARD.md` for the full contract.

Create/update the canonical dataset:

```bash
PYTHONPATH=src python backtest/fetch_previous_week.py --weeks 4 --overwrite --mark-standard
```

This writes a persistent `standard_dataset.json` pointer. Once it exists, sensitivity analysis defaults to that dataset automatically:

```bash
PYTHONPATH=src python backtest/analyze_sensitivity.py
```

## Resume after a bridge timeout

If MT5 raw M15/H1/H4 files were already written but freezing the replay was interrupted, rebuild without downloading history again:

```bash
PYTHONPATH=src python backtest/fetch_previous_week.py \
  --week-start 2026-08-10 --weeks 4 --symbols XAUUSD \
  --reuse-raw --overwrite --mark-standard
```

For long sensitivity runs it is also valid to run one standard symbol at a time with `--symbols EURUSD` or `--symbols XAUUSD`; both still resolve and verify the same canonical `standard_dataset.json`.

## Canonical baseline run

Run production V1 defaults against the canonical dataset without parameter optimization:

```bash
PYTHONPATH=src python backtest/run_standard_backtest.py
```

The result is written to `<standard-dataset>/standard_benchmark.json` and is the regression baseline for future strategy changes.

## Controlled exploration

`exploration_v1` broadens strategy admission for research without changing production scanner/risk/execution behavior. See `EXPLORATION_V1.md`.

Run the current 8-week research set:

```bash
FOREX_AI_RUNTIME_ROOT=~/apps/forex-ai PYTHONPATH=src \
  python backtest/run_exploration_v1.py --symbols EURUSD
FOREX_AI_RUNTIME_ROOT=~/apps/forex-ai PYTHONPATH=src \
  python backtest/run_exploration_v1.py --symbols XAUUSD
```

Outputs are persisted under `~/apps/forex-ai/backtest/research/exploration_v1/` by default.

## Trend-pullback research tools

These scripts are read-only counterfactual research tools. They resolve the canonical dataset pointer and never mutate live strategy parameters:

- `analyze_entry_timing.py` — candidate ordinal, MFE/MAE, side/day/session and expiry behavior.
- `analyze_cluster_entry_policy.py` — compare entering the 1st/2nd/3rd/4th confirmation inside one setup cluster.
- `analyze_trend_exit_grid.py` — target-R × expiry robustness, including week-by-week expectancy.
- `analyze_session_filter.py` — UTC-session behavior with per-week breakdown.
