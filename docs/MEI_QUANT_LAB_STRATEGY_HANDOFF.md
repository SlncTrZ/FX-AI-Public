# Mei-Quant-LAB → FX-AI: Strategy Handoff and Lifecycle Rules

**Status:** Integration contract — Package-based Strategy Intake (schema 4 self-contained packages under `deploy/strategies/`). The legacy schema-3 intake script `scripts/import_lab_package.py` was removed; legacy `v3/lab_*` modules remain in the source tree. Package intake does not grant permission to trade. The 2026-11-13 baseline below is historical context.
**Reviewed against:** FX-AI Git `2d3fb676`; Mei-Quant-LAB Git `d9980629` (2026-11-13)  
**Audience:** Research, strategy implementers, runtime maintainers, Owner and release reviewers  
**Boundary:** Mei-Quant-LAB validates research; FX-AI owns deployment, execution risk, account binding and broker operations.

**2026-11-26 Python-native clarification (supersedes MQL5-default wording below):** the current intake unit is a Python-native Strategy Package (`manifest.yaml`, `strategy.py`, `parameters.py`, `config.yaml`, `tests/`, `evidence/`). A LAB handoff whose implementation is Python must ship that frozen package source and hash; MQL5 `.mq5`/`.ex5` source, binary hash and Model-4 real-tick evidence apply only to strategies whose LAB research authority is genuinely MQL5-derived legacy. Neither path is loaded before an exact reviewed pin exists, and neither path grants TRADE. The only accepted order is: inert verification (no code execution) → reviewed pin/seal approval in `deploy/strategy-package-pins.json` → verified load of the pinned bytes → SHADOW instance → scanner and executor ACK.

**2026-11-25 compatibility note:** Historical certificate/ledger artifact integrity is not itself the current importer controlled-use contract. Verify exact certificate/ledger/source/binary/set bytes and scope via the existing private intake, then establish the current policy/use authorization, frozen Python adapter, dependency closure and parity. A local legacy certificate lacking the importer approval_status/specification contract must not be converted into a new approval by an agent. Follow LAB's current research and independent holdout authorization; never unseal or regenerate historical evidence to make migration pass. No private artifact or source belongs in the public package tree.

## 1. Non-negotiable separation

- **Mei-Quant-LAB** owns strategy hypotheses, the research implementation in whichever native form it uses (Python evaluator/package or, for legacy LAB strategies, MQL5), historical datasets, backtest/research policy, OOS use, report/position-lineage costs, Monte Carlo, frozen source/binary/config hashes and certification receipts.
- **FX-AI** owns approved evaluator/adapter, strategy instances, Owner-adjustable financial Operating Profiles and global limits for all strategies, account/symbol contract, sizing/reservations, execution/reconcile, SHADOW/TRADE, UI/audit. LAB registers original default risk and observed DD; [Strategy Authority](STRATEGY_AUTHORITY.md) governs. No Alpha edit to fit risk.
- LAB certificate `CERTIFIED_FOR_CONTROLLED_USE` means **eligible for controlled integration**, **not** `TRADE`, broker send, production arm or an installed plugin. It is not a discretionary fifth LAB research gate: FX-AI checks *runtime parity and operating safety*, not the research result again.
- Never execute untrusted `.mq5`, `.ex5`, `.py`, a YAML `module` value, or strategy code downloaded from a report in the active trading process. No strategy is given direct `order_send`/broker credentials.
- Promotion is **pull-based and human-approved**: LAB never mutates runtime config/services/binding/release/profile. New acknowledged instances default SHADOW; no implicit ARM/DISARM. [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) and [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) govern ENTRY.

## 2. Source-of-truth references (2026-11-13)

| Contract | Existing implementation |
| --- | --- |
| LAB certificate creation | Mei-Quant-LAB `engine/strategy_registry.py` |
| LAB research policy | Mei-Quant-LAB `docs/AGENT_RULES.md`, `docs/TRADE_FREQUENCY_POLICY.md`, effective `config/lab_config.yaml` |
| FX-AI strategy/evidence types | `src/forex_ai/strategy/contracts.py` (V1 deleted 2026-11-16) |
| FX-AI parameters and known IDs | `src/forex_ai/strategy/config.py` |
| FX-AI evaluator routing and symbol scope | `src/forex_ai/integration/engine.py` — `production_strategy_bindings()` and `strategy_evaluators()` |
| FX-AI context/entry capabilities | `src/forex_ai/strategy/capabilities.py` |
| FX-AI instance config / CAS | `src/forex_ai/dashboard/owner_controls.py` |
| FX-AI revision, ACK and crash fence | `src/forex_ai/dashboard/strategy_controls.py`, `src/forex_ai/strategy/config_transaction.py`, `docs/STRATEGY_CONTROLS.md` |
| FX-AI config worker notification | `src/forex_ai/runtime/strategy_worker.py` |
| FX-AI existing source extension guide | `docs/CUSTOM_STRATEGY_GUIDE.md` and `docs/RUNTIME_POLICY_CONTRACT.md` |

**Current limits (updated 2026-11-25):** Strategy Packages under `deploy/strategies/` are self-contained (`manifest.yaml`, `strategy.py`, `parameters.py`, `config.yaml`, `evidence/`) and require explicit pin approval in `deploy/strategy-package-pins.json` before runtime loading. Legacy `scripts/import_lab_package.py` was removed; a new package is never enabled just by editing YAML.

### FX-AI display naming for imported LAB strategies (Owner decision, 2026-11-23)

Trong UI, chiến lược từ Mei-Quant-LAB thuộc **nhóm B** và dùng tên `MQL - <SYMBOL> <Strategy Name> <Decision Timeframe>`, ví dụ `MQL - XAUUSD Pullback Fortress M15`. Chiến lược built-in thuộc nhóm A1 Trend Following, A2 Mean Reversion, A3 Breakout/Momentum hoặc A4 Macro Fundamental/Super Nova. Xem [Strategy Protocol — §0.1](STRATEGY_PROTOCOL.md) để biết toàn bộ taxonomy.

`SYMBOL` lấy từ cặp tiền canonical **duy nhất của instance đã cấu hình**; `Timeframe` lấy từ tham số quyết định thực tế. Chỉ hiển thị một khối certification của đúng cặp đã cấu hình, không nhân bản certification sang danh sách symbol mà plugin có thể hỗ trợ. Nếu chưa cấu hình hoặc multi-symbol, UI báo scope chưa xác định thay vì bịa nghiên cứu/certification; không tự chuyển chế độ hay giới hạn execution. Đây chỉ là tên hiển thị: giữ nguyên `strategy_id`, `certification_id`, evidence hashes và quyền sử dụng.

## 3. Rules for a candidate to leave LAB

The LAB must issue its existing StrategyPackage only after its actual policy gates are evidenced, including the frozen artifacts that apply to the implementation form (Python package source bytes and hash for a Python-native strategy; MQL5 source/binary hashes and primary real-tick evidence (Model 4) only for a legacy MQL5-derived strategy), usable blind OOS authorization, completed net cost/position-lineage reconciliation and approved Monte Carlo receipts. A `COMPLETED` suite run, leaderboard score, an undefined/no-loss PF substituted as 99 or an overlapping spent holdout is **not certification**.

The existing LAB `engine/strategy_registry.py` package already contains: `package_version`, `certification_id`, `approval_status`, `use_authorization`, `ea_name`, `source_snapshot`, `source_sha256`, `binary_sha256`, `policy_version/hash`, `oos_snapshot_sha256`, `oos_trade_pnl_sha256`, `experiment_fingerprint`, strategy specification, IS/OOS evidence, Monte Carlo and `fx_ai_parity_checklist`. Reuse these, do not invent a parallel authority. `ea_name`/`binary_sha256` exist because that LAB registry was built around MQL5 EAs; a Python-native handoff maps them to the frozen package identity and file hashes instead of adding a second approval mechanism.

The LAB export must provide:
1. Read-only copy of the frozen implementation and independently verified hashes: for a Python-native strategy, `manifest.yaml` + `strategy.py` + `parameters.py` + `config.yaml` + `evidence/` with their SHA-256 inventory; for a legacy MQL5-derived strategy, its immutable `.package.json`, frozen `.mq5` and source hash. Verify any binary/`.set` bytes referenced by the manifest; a filename or claimed hash alone is not proof.
2. **Strategy specification:** canonical ID/version, symbols and broker suffix mapping expectations, timeframe roles, closed-bar timing, entry/exit/invalidation, sizing, stop/target geometry, order type/expiry, session/timezone, missing-data behavior and dependencies.
3. **Evidence manifest:** report IDs, approved stage/gate status, policy hash, chronological data provenance, OOS split eligibility, net deal-lineage cost reconciliation and measured limitations. No passwords, tokens, login identities or private host paths in the portable package.
4. **Use authorization:** integration allowed for SHADOW/demo only; live eligibility remains pending FX-AI validation and explicit Operator ARM. No automatic live activation.
5. **Compatibility declaration:** is the strategy single-entry, smart-limit, multi-leg, basket or requires an independent runtime? If unsupported by FX-AI, reject with a concrete capability code.

## 4. Import / add a completely new algorithm to FX-AI

**New package standard (Owner direction 2026-11-25):** [Strategy Protocol §0.2](STRATEGY_PROTOCOL.md#02-strategy-package-lifecycle-policy--owner-approved-direction-2026-11-25) supersedes the legacy single-file/core-ID authoring procedure for scoped packages. One independent instrument + decision TF + original preset + version/evidence identity; reuse shared algorithms only through pinned libraries. LAB evidence is not FX-AI TRADE authorization. Preserve existing private source/certificate trust path; public package metadata cannot claim LAB authority. The schema4 verified loader is local SHADOW-only staging; private LAB package integration, release pins, migration and full acceptance remain open. Existing legacy importer must not be bypassed.

**Historical schema3 integration path (retained for legacy/private compatibility; not the authoring standard for new Strategy Packages):**

1. **Intake:** Operator selects the certified package ID and immutable source revision. Verify package schema, file sizes/paths, source and referenced artifact hashes, research authorization and signed/approved provenance. Reject duplicate/conflicting IDs, malformed metadata, arbitrary command/module paths, missing evidence and unsupported versions. Record a staging receipt; no current runtime YAML changes.
2. **Translate strategy semantics:** For a new scoped package, implement the deterministic Python evaluator as the package `strategy.py` (same `MarketSnapshot, StrategyConfig, datetime -> StrategyResult` contract) and the strict typed model in `parameters.py`; do not add a Core ID, alias or symbol allowlist. The historical `src/forex_ai/strategy/v3/plugins/` single-file location is legacy compatibility only. For a separate verified MT5 EA route, first design an execution adapter that cannot bypass FX-AI's broker/risk path; **not** a direct EA trade permission.
3. **Typed parameters:** New scoped packages define their strict model in `parameters.py`, original preset in `config.yaml` and identity in `manifest.yaml`. Bound inputs/lookback and reject missing required data. MQL5 input blocks or EA `.set` files are not the current Python-native preset format; they apply only to a legacy MQL5-derived handoff and must be translated and re-frozen, never read at runtime.
4. **Route evaluation:** Register the plugin through the verified V3 Registry by pinning the package; the production path resolves configured IDs through `production_strategy_bindings()` in `integration/engine.py` (V3 registry only; `STRATEGY_EVALUATORS` was removed with V1/V2). Review `strategy_eligible_for_symbol()`, `strategy/capabilities.py`, context adapters, history planner, scanner/executor and dashboards. A registry entry alone does not grant symbol or execution eligibility. An algorithm using multi-leg/hedging/baskets requires its own fill-dependency/partial-fill/ownership review.
5. **Parity test:** Replay identical frozen inputs through the LAB research implementation and the FX-AI package evaluator, compare closed-bar timing and time zones, signals, symbol/volume, direction, SL/TP, invalidation, session and lifecycle invariants. For a legacy MQL5-derived strategy, the MQL5 source/binary/parameter hashes and the Python port identity must remain linked; for a Python-native strategy the frozen package digest is the linkage. Differences or unverifiable broker cost/contract assumptions remain BLOCKED.
6. **Regression & release:** Test future-bar leakage, missing/stale data, symbol suffixes, broker contract/filling/expiry, duplicate dispatch, kill/disarm, account switching, rollback, adverse exceptions and no-send SHADOW. Introduce reviewed source with the **existing sealed release** process; never hot-import arbitrary Python into a running worker.
7. **Instance creation:** Only after the strategy type ships as installed code, create a bounded instance via Owner `POST /api/owner/instance-config` (CAS revision, `instance_fingerprint: "NEW"`, known `strategy_type`), beginning with `run_mode: shadow` (schema 3 rejects `observe`). Wait for worker-applied ACK; saved YAML is not proof that the worker is running the new version.
8. **Controlled operation:** [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection) and [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md). First ACK defaults SHADOW; ARM and applied qualified TRADE are required. No extra manual per-entry approval. Phase 0 remains SHADOW staging; financial limits per Strategy Authority.

**Package Intake Flow (Schema 4):** `verify_package (inert, no code execution) → reviewed pin approval in deploy/strategy-package-pins.json → load_verified_package (pinned bytes only) → configure_shadow_instance → verify scanner AND executor ACK`. Pin approval strictly precedes load: an unpacked or unapproved folder is reported inert and never imported, and there is no "load then approve" path. It must verify manifest/dependency/preset SHA-256 bytes, preserve audit history, reject unpinned or tampered code, and never perform `TRADE`/ARM.

## 5. Configuring an already registered strategy

For a *known* legacy schema3 `strategy_type`, the Owner API can create multiple instances and change bounded parameters/scope/mode subject to current guards. New scoped package instances lock instrument/decision TF/version/original preset; use only the matching qualified package, with separate approved operating inputs when supported. A human-readable YAML **fragment** (not a complete deployable configuration) is:

```yaml
# Merge into an otherwise valid existing runtime strategy.yaml.
# The strategy type and parameters below are examples of an already registered type.
strategies:
  lab_xau_shadow_01:
    strategy_type: supertrend_volume
    version: "2.0.0"
    run_mode: shadow
    symbols: [XAUUSD]
    parameters:
      decision_timeframe: M15
      supertrend_period: 10
      supertrend_multiplier: 3.0
      min_volume_ratio: 1.2
      target_r: 1.5
      expiry_minutes: 60
```

This example shows **configuration syntax**, not a successful LAB handoff or approved strategy. Preserve all other required production strategy entries in the active YAML; `_compile()` refuses missing required types. `XAUUSD` must resolve to a real broker symbol with compatible risk/contract properties. The actual accepted model defaults and Owner API CAS must be checked rather than guessing a parameter name/value.

**Prefer Owner's CAS-backed API over direct YAML edits.** It verifies known type and strict parameters, checks `revision`/`instance_fingerprint`, records audit, writes under durable crash barrier and notifies workers. Owner requests must carry the currently sealed `X-Forex-AI-Release` identity. Never bypass this fence for convenience. No package is permitted to overwrite all of `config/strategy.yaml`, `risk.yaml`, account bindings or Owner controls as an import side effect.

## 6. Hot reload and version transitions

| Change | Supported state / required path |
| --- | --- |
| Change inputs or SHADOW/TRADE | Owner CAS/durable YAML/actual config ACK; schema4 immutable scope/original preset and separate financial Operating Profile, SHADOW first; explicit qualified TRADE. Financial ACK and native adapters still need full conformance. In-flight broker call never interrupted |
| Add a scoped instance | Schema4 package_lifecycle preview/confirm with exact reviewed pin, NEW instance identity and SHADOW first; config ACK, no automatic TRADE. See [Strategy Controls](STRATEGY_CONTROLS.md). |
| Add an entirely new algorithm | **Not a true code hot reload today:** code-reviewed release + parity/tests + registration; then create SHADOW instance |
| Upgrade/replace evaluator implementation | **Target:** build new immutable version and serial worker switch/rolling restart with persistent old version for in-flight intents; never `importlib.reload` on a trading worker |
| Stop live entries for one instance | **Current:** move to SHADOW, which **continues evaluation**. Stop evaluation requires target pause/removal lifecycle; not a third trading mode |
| Remove/archive an instance or strategy type | Public schema4 staging implements logical pause/remove/retire with retained origin; LAB/private legacy integration, positive drain, archive and physical removal still require guarded migration under Protocol §0.2. No generic delete API. |

**Important for retirement:** Never unlink/delete a strategy plugin or originating instance while pending intents, unknown broker outcomes, open positions, grid baskets, unresolved claims, or risk reservations still reference it. Existing CLOSE/CANCEL/reconciliation must continue using the frozen origin strategy/version/policy. Owner approved source-only Grid DCA retirement on 2026-11-24; this does not permit deploying the removed plugin over unresolved exposure. Preserve the existing deployed revision until positive drain and config migration are separately accepted; keep legacy ledger and historical artifacts. `PAUSED` means no new candidates, **not** permission to abandon protective management. Archive manifests/config/receipts; deleting historical journal or reassigning a position to another instance is forbidden.

A safe future switch is: seal staged version → validate compatibility and readiness → fence only new admissions for affected instance → wait for no in-flight mutation or retain pinned old worker for unresolved state → compare-and-swap active version → receive worker ACK → allow only separately authorized entries. Failure leaves previous verified code/config active and no duplicate send; partially switched state enters recovery.

## 7. Minimal acceptance checklist for each strategy

| Gate | Pass criterion |
| --- | --- |
| Research | LAB valid certificate and the receipts that apply to the implementation form (Python package source hashes, or legacy MQL5 source/binary/Model-4 evidence); no spent OOS reuse |
| Provenance | Exact package identity/hash; Python-native source for a Python package, MQL5 source/binary only for a legacy artifact; no arbitrary executable path or credential in artifact |
| Semantic parity | Golden signal replay between the LAB research implementation and the FX-AI package evaluator (MQL5 ↔ Python only for a legacy MQL5-derived strategy); no future-bar use |
| Runtime config | Known type, strict params, scoped symbols, unique instance ID/fingerprint, matching release |
| Operational | Worker actual ACK, reload under serial dispatch, no duplicates, no stale revision |
| Safety | Broker account/contract binding; risk/reconcile, KILL/DISARM, pending/unknown recovery remain fail-closed |
| Change control | SHADOW first, documented rollback, no live auto-ARM |
| Retire | Proven zero unresolved exposure or retained pinned protective handler; archive retained |

**Do not promote** from a source-only test, a passing YAML parse, a LAB leaderboard row or a successful package copy. A fresh FX-AI runtime parity/operation receipt is required. This is an integration/safety gate, **not** a fifth research-optimization gate.

## 8. Ownership and final operating rule

LAB may publish **candidate packages**; FX-AI may **import approved candidate specifications**, never execution permission. New code belongs to a reviewed release; parameter/mode changes can use existing hot reload. Owner explicitly authorizes activation and separately controls account ARM. Every failure retains last-known-good and full audit history; stop or escalate rather than reducing safety checks.

**Implementation status:** see the current source, Strategy Protocol §0.2, and dated acceptance evidence. Importer and logical schema4 lifecycle exist locally; actual private-package qualification, version migration/archive, worker/rollback and positive drain acceptance remain open. Do not use this handoff as a second implementation backlog.

## Research approval versus current package authority

LAB certification or a historical research receipt is not an FX-AI ENTRY grant. The unified [Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md) uses reviewed pins and exact runtime package scope for every strategy. Separate six-month FX-AI expiry and Telegram alerts were retired. Retain original LAB evidence and limitations; pinning does not certify full lifecycle parity or replace Owner authorization.

Canonical references: [BACKTEST_PROTOCOL](BACKTEST_PROTOCOL.md) · [PRIVATE_STRATEGY_PLUGINS](PRIVATE_STRATEGY_PLUGINS.md).

## Operating Profile and research export boundary

Use the same FX-AI financial resolver as scanner/fresh dispatch; LAB original risk/default DD/evidence remain immutable. Separate Operating Profile hashes do not qualify changed-profile results. `research/profile_export.py` and `research/shadow_comparison.py` are source helpers, not accepted universal runtime export/replay/ranking. Export exact original/profile/effective identity and account-native units; missing PnL remains unavailable. LAB owns economic qualification; FX-AI owns execution/financial enforcement. See [Strategy Authority](STRATEGY_AUTHORITY.md) and [Backtest Protocol](BACKTEST_PROTOCOL.md).
