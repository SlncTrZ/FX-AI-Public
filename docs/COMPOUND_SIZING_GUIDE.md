# Sizing and Level implementation guide

Classification: GUIDE. [Strategy Authority](STRATEGY_AUTHORITY.md) is canonical financial policy (SSOT-01/02 decided). FX-AI manages effective risk for every strategy, preserving original research. No separate financial authority here.

- Prefer compounding. Native equity and Level: [MT5 Account-Driven Runtime](MT5_ACCOUNT_DRIVEN_RUNTIME.md), [Runtime Policy](RUNTIME_POLICY_CONTRACT.md); source bands [sizing-policy.json](../config/sizing-policy.json).
- Broker loss/volume/margin: [broker_engine.py](../src/forex_ai/risk/broker_engine.py). Minimum-lot floor and actual exposure follow [Strategy Authority](STRATEGY_AUTHORITY.md#compound-sizing-and-broker-minimum-lot). Current source enforces true minimum-lot exposure and account hard caps for explicit sizing modes; full per-instance/fund parity remains open.
- Do not edit Alpha/SL/TP to fit risk. Price-grid tolerance separate; verify actual costs, units and frozen approval. Historical DD is not a guarantee.

- `risk/capital_profile.py` is the one resolver for scanner, fresh dispatch and account-aware UI. `risk/exposure_capacity.py` and `risk/reservations.py` merge broker and journal capacity atomically, permitting same-lot fresh deltas within verified headroom. Do not copy nominal risk/trade as a hard cap or invent cashflow/virtual capital; refer to [account HWM](MT5_ACCOUNT_DRIVEN_RUNTIME.md#cashflow-adjusted-account-hwm-and-provenance).
- The fresh dispatch worker reprices the exact approved lot. Full installed and all-adapter conformance remains open.
