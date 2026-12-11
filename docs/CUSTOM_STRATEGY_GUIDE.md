# Developing independent candidate producers

Classification: V3 SOURCE NAVIGATION GUIDE. [Strategy Protocol](STRATEGY_PROTOCOL.md) and [Strategy Authority](STRATEGY_AUTHORITY.md) define scoped package and financial boundary. Plugin owns signal/geometry/exit logic and registers original defaults; do not create second sizing/admission authority. [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) governs external strategies.

Read `src/forex_ai/strategy/contracts.py`, `strategy/v3/base.py`, `strategy/package_manifest.py`, `strategy/v3/package_loader.py`, `strategy/v3/registry.py`, `strategy/config.py` and `integration/engine.py` (module paths under src/forex_ai). Strategy-specific evaluator and typed parameters live in the exact scoped `deploy/strategies/<INSTRUMENT>/<TF_Name>/` package. This is an extension contract, not permission to trade.

1. Define the hypothesis, canonical type/version, eligible instruments, entry/bias/management timeframe roles, trigger/invalidation, session timezone, stop/target geometry and expiry.
2. Add strict bounded typed parameters and explicit candidate evidence; unknown keys fail. Return structured rejection for missing/stale/insufficient required data. Compute warm-up from all dependencies, including seed/displacement/right-confirmed pivots; do not copy a fixed minimum30 example.
3. Consume only closed and actually available-as-of data. Required H1 UNKNOWN cannot pass. Future news/pivots cannot be backdated.
4. Bind one exact package identity/version/instrument/decision TF. Preserve historical decoding only where reviewed; no new central ID list or alias-based activation. Start SHADOW under approved source scope; evaluators never call broker-send APIs.
5. Preserve strategy-owned Alpha/geometry, register original financial defaults and use FX-AI-managed sizing/risk per Strategy Authority. Preserve shared intent/execution integrity and diagnostic-only Decision semantics. Registration does not automatically wire all research/API/UI paths or grant execution eligibility.
6. Under explicit broker-inert test scope, verify strategy semantics, future-perturbation causality, config/asset/TF isolation, missing data, alias dedup, SHADOW zero-send and final controls. No tests were run here.

## Concrete integration map

Use the existing reviewed scoped package inventory as navigation, not a recommended trading policy:

1. Implement `strategy.py` using existing V3 BaseStrategy and decorator contract; define strict typed `parameters.py`, immutable original `config.yaml`, package `tests/` and `evidence/`. Return StrategyResult, not a broker request.
2. Verify manifest and exact relative-file hashes, scope and metadata; include reviewed dependency lineage where applicable. Never edit a frozen preset or old reviewed pin to obtain PASS.
3. Reviewed release pin permits exact package registration via existing V3 registry/loader. Unreviewed folders remain inert. A normal package does not require generic config/registry/engine ID-table changes.
4. Use the schema4 package lifecycle Owner preview/confirm API to create SHADOW instances in approved runtime scope. Keep Owner financial Operating Profile separate from Original Preset; use [Strategy Authority](STRATEGY_AUTHORITY.md) and [Strategy Controls](STRATEGY_CONTROLS.md).
5. Inspect real scanner/executor/research consumers; verify scope, immutable candidate geometry, effective policy, stale revision rejection and SHADOW zero-send. Registry presence or synthetic qualification does not grant ENTRY.

### Minimal rejection example

This illustrates the existing result contract inside an evaluator; it is not a complete registered strategy or a tested implementation:

```python
if required_data_missing:
    reason = "REQUIRED_DATA_UNAVAILABLE"
    evidence = DecisionEvidence((reason,), {})
    return StrategyResult(None, None, evidence, (reason,))
```

`DecisionEvidence` and `StrategyResult` are imported from `forex_ai.strategy.contracts`. A successful setup must use the actual `CandidateEnvelope`/`build_candidate` contract and valid instrument geometry; do not invent a fill or send directly. Current evaluators contain known warm-up/UNKNOWN shortcomings, so copying an existing guard verbatim does not prove readiness.

### Acceptance before runtime configuration

Under a separately approved isolated test scope, cover the real validated YAML loader, binding uniqueness, requested timeframe/history, structured rejection, candidate identity, future-data perturbation, and asset/parameter isolation. Assert that SHADOW produces no executable intent or broker call. Then review scanner and executor consumers independently. No example in this guide authorizes a runtime config edit, activation or broker test.

Multiple instances retain distinct identity/effective financial profile with exact scoped package. Reuse single FX-AI financial authority, preserve original and old position lineage. Research uses immutable manifests, chronological held-out data and full costs; no copied result auto-promotes a producer. See [architecture](ARCHITECTURE.md), [configuration](../config/STRATEGY_CONFIG.md), [research protocol](BACKTEST_PROTOCOL.md).

Canonical references: [STRATEGY_CERTIFICATE_POLICY](STRATEGY_CERTIFICATE_POLICY.md).
