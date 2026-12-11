# Keylevel Breakout — XAUUSD/M30 Strategy Package (self-contained)

The package owns its evaluator (`strategy.py`) and typed preset schema
(`parameters.py`). Evaluator content was moved verbatim from the built-in source
`src/forex_ai/strategy/v3/plugins/keylevel_breakout.py`; signal rules, indicators and SL/TP math are unchanged.

- Identity: `xauusd_m30_keylevel_breakout` v2.0.0, `XAUUSD`, M30, closed-bar clock, one instance scope.
- Financial policy: FX-AI Owner profile/caps. The preset is the shipped
  `config/strategy.yaml` instance mapping; FX-AI does not edit Alpha/geometry.
- Evidence: none. This package does not re-certify and does not grant TRADE.
- Approval: manifest is **not** in `deploy/strategy-package-pins.json` (reviewed
  allowlist stays empty), so no loader can activate it.
- Transition: the legacy source module is retained only until the delete-all step;
  packaged execution does not import it.
- Limits: synthetic manifest/scope tests only; no broker, live config, deployment
  or new economic evidence. Shared dependency pins declare reviewed inputs, not a
  complete transitive closure.
