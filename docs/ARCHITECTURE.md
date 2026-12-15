# FX-AI System Architecture

**Classification:** System Topology & Architectural Reference.
**Canonical Authorities:** [Strategy Authority](STRATEGY_AUTHORITY.md) · [Strategy Protocol](STRATEGY_PROTOCOL.md) · [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) · [News Ingest](NEWS_INGEST.md).

FX-AI separates alpha generation from financial governance. Reviewed strategy packages own entry/exit geometry, while FX-AI enforces account-bound capital limits, atomic order claims, broker readback reconciliation, and Owner-gated execution authority.

---

## 1. End-to-End Execution Pipeline

```text
MT5 Resync / Ticks ──► Symbol Resolver & Contract Fingerprint
                           │
                           ▼
Dynamic History Planner & Market Snapshots (with Weekend/Closure Guards)
                           │
                           ▼
Multi-Instance Strategy Bindings (instance_id, symbol, config_fingerprint)
                           │
                           ▼
Package Evaluators (Fail-Closed H1 Trend Bias, Dynamic Warm-up)
                           │
                           ▼
Candidate Journal (Immutable Envelope & Provenance v1)
                           │
         ┌─────────────────┴─────────────────┐
         ▼                                   ▼
Shadow Simulator (isolated)         Advisory Provider Registry (ADVISORY_ONLY)
                                             │
                                             ▼
                        Effective Capital Policy + Broker-Aware Sizing
                                             │
                                             ▼
                        Deterministic Portfolio Arbiter (Ranking, Order Counts & Instance Quotas)
                                             │
                                             ▼
                        Broker Exposure + Reservation Union (BEGIN IMMEDIATE)
                                             │
                                             ▼
                        Pre-Send Final Fences (Controls, Release ID, Mapping, Fresh Risk)
                                             │
                                             ▼
                        Multi-OS File Lock (fcntl / msvcrt) ──► SEND_STARTED
                                             │
                                             ▼
                        Broker Dispatch ──► Positive Readback & Protection Lifecycle
```

**Core Source Anchors:** `src/forex_ai/mt5/symbols.py`, `src/forex_ai/strategy/history_planner.py`, `src/forex_ai/strategy/common/h1_bias.py`, `src/forex_ai/risk/portfolio_arbiter.py`, `src/forex_ai/risk/reservations.py`, `src/forex_ai/execution/claims.py`, `src/forex_ai/execution/locking.py`, `src/forex_ai/execution/fences.py`, `src/forex_ai/execution/lifecycle.py`.

---

## 2. Strategy Package Catalog & Isolation

```text
deploy/strategies/<INSTRUMENT>/<TF_Name>/  (manifest, strategy, parameters, config, evidence)
deploy/strategy-package-pins.json          (reviewed allowlist: folder -> manifest SHA-256)
                 │
                 ▼
package_release.read_reviewed_pin_index ──► registry.ensure_loaded (byte inventory verified)
                 │
                 ▼
strategy/config.py (schema 4) ──► instance_id == package_id
   (version + package_fingerprint + single symbol + frozen preset + shadow|trade mode)
   (separate operating_profiles -> account-scoped effective risk policy)
                 │
                 ▼
history_planner ──► pure package evaluator ──► candidate / shadow / guarded execution
```

- `src/forex_ai/strategy/` is a pure runtime/library tree; no strategy algorithm is hardcoded in `src/`.
- Modifying parameters of one instance (e.g., BTCUSD) never alters the `config_fingerprint` or execution state of another instance (e.g., XAUUSD).

---

## 3. News Ingest & Macro Pipeline

```text
fx-news (sender cadence depends on channel configuration)
  └─► HTTPS POST /api/news/ingest (Bearer key, single Host, 250 KB cap, no cookies)
        └─► OwnerGateway allowlist & key verification
              └─► Dashboard backend (BEGIN IMMEDIATE)
                    ├─► Existing key: same hash → 202 DUPLICATE; changed hash → 409
                    └─► New key: dedupe + NEWS_D3_RELEVANCE receipt
                          ├─► RESEARCH_ONLY: commit → 202 ACCEPTED; no Pass 1
                          └─► INGESTED: add two flows + one pending job, commit → 202 ACCEPTED
                                └─► forex-ai-macro-pass1 (2s poll, ≤3 attempts, 2h window)
```

- Webhook ingestion has zero `ENTRY` authority: it never creates candidates, order intents, or control state mutations.
- The structured calendar is stored independently from the account journal. `scripts/scan_candidates.py` checks coverage and blackout at admission; `scripts/execute_pending.py` rechecks before dispatch. Unverified coverage blocks new entries, without consulting any news model.
- Pass 1 classifies catalyst relevance for strategy evaluation; Pass 2 runs asynchronously as `ADVISORY_ONLY` telemetry. Contract details: [News Ingest](NEWS_INGEST.md).

---

## 4. Market Resilience, Closures & H1 Cross-Check

- **Resilience & Weekend Handling (`src/forex_ai/runtime/resilience.py`, `market_schedule.py`):**
  - Recognizes daily rollover breaks (`20:00–23:59 UTC`), Exness-style Sunday morning crypto maintenance (`07:00–08:59 UTC`, `<= 30m`), and Owner-reviewed entries in `config/market-closures.yaml` (`market_closures.py`).
  - Non-crypto symbols (FX/Metals) during weekend closure (`Fri 17:00 NY -> Sun 17:05 NY`) emit `SymbolContract(session_open=False, trade_allowed=False)` without degrading system health, preserving `contracts_fingerprint` across weekend transitions so 24/7 crypto feeds remain `HEALTHY`.
  - Crypto symbols remain strictly fail-closed (`STALE_TICK`) 24/7 outside reviewed maintenance windows.
- **H1 Market Intelligence & AI OHLC Cross-Check (`src/forex_ai/market/h1_vision.py`):**
  - Quantitative H1 Market Intelligence is complemented by `H1_VISION_D3_REVIEW` (`transport="openai_ohlc"`), sending 24 closed H1 OHLC bars plus the forming bar to an OpenAI-compatible reasoning/vision endpoint (`FOREX_AI_H1_VISION_MAX_TOKENS` optional, 1 MB response budget) strictly as observational telemetry.

---

## 5. Subsystems & Safety Invariants

### Candle export

`runtime/candle_export.py` writes `candles_latest.json`: 50 closed bars per timeframe (M1, M5, M15, M30, H1, H4). Rollover and weekend gap checks start at the prior bar's close. H1 Vision uses its own input window.

### Steward Agent v1

`deploy/forex-ai-steward-agent.timer` schedules `deploy/forex-ai-steward-agent.service` every four hours. The service runs `scripts/run_steward_agent.py`; `learning/steward_attribution.py` reads outcomes and `learning/steward_agent.py` ranks strategies and records `STEWARD_ADVISORY_DECISION`. In opt-in active ranking, `STEWARD_INTERVENTION` records an applied intervention and `STEWARD_SHADOW_DEMOTION` identifies a shadow-first decision. See [Steward limits and fallback](RUNTIME_POLICY_CONTRACT.md#steward-agent-v1).

### Safety invariants

| Subsystem | Key Architectural Guarantees |
|---|---|
| **Account & Baseline (`P2`)** | Explicit `FOREX_AI_SYMBOL_MAP` per account; SHA-256 contract fingerprinting detects server/contract drift; `V0` baseline anchored once to audited initial equity (`record_initial_baseline_if_absent`). |
| **Advisory & Sanitization (`P4`)** | `intelligence/sanitization.py` strips credentials, logins, servers, and comments before outward calls; providers are strictly `ADVISORY_ONLY`. |
| **Journal Schema v17 (`P5`)** | 61 tables in `src/forex_ai/journal/db.py` (`SCHEMA_VERSION = 17`); atomic `BEGIN IMMEDIATE` migrations with rollback on failure. |
| **Portfolio & Sizing (`P6`)** | `capital_profile.py` + `broker_engine.py` enforce native lot/loss/margin limits; `exposure_capacity.py` + `reservations.py` unify broker exposure and durable `PENDING`/`INFLIGHT`/`OPEN` reservations. |
| **Atomic Dispatch (`P7`)** | Unique DB claim (`account_candidate_claims_v1`), inter-process `fcntl.flock`/`msvcrt.locking`, final pre-send fences, immutable original R, and `EmergencyReduceOnlyAuthority` during `DISARM`/`KILL`. |
| **Owner Controls & UI Truth (`P8`)** | Revision CAS, $\le 2048$ byte payloads, `RELEASE_IDENTITY_UNTAGGED` fence blocking `ARM`, and 5-state UI truth (`desiredMode`, `savedMode`, `appliedMode`, `effectiveMode`, `readinessState`). |

Canonical references: [STRATEGY_PROTOCOL](STRATEGY_PROTOCOL.md) · [RUNTIME_POLICY_CONTRACT](RUNTIME_POLICY_CONTRACT.md) · [STRATEGY_AUTHORITY](STRATEGY_AUTHORITY.md).
