# FX-AI Strategy Protocol V3 — LAB Handoff, Plugin Runtime & Execution

**Status:** Canonical strategy package/evaluator contract. §0 is the dated 2026-11-16 historical cutover; §0.2 is the approved Phase 0 target with partial schema4 source implementation. Neither is current release/runtime acceptance.
**Authority:** Owner (2026-11-14)  
**Baseline inspected:** FX-AI Git `2d3fb676e2efb12016700a7a4180c5f9d1c86121`  
**Scope:** Strategy layer and its integrations. Existing MT5 broker client, Journal, Owner UI, market infrastructure and protective reconciliation are reused. Shared financial arbitration is not an independent policy authority. See [strategy authority](STRATEGY_AUTHORITY.md).
**Authority scope:** This document owns strategy package/evaluator interface and lifecycle requirements; financial, certificate and runtime permission domains follow [SSOT INDEX](INDEX.md). A path, command, decorator, method or YAML example marked **TARGET V3** is a specification, **not** an assertion that the implementation already exists.

**Baseline note:** the inspected hash above is the historical audit baseline; current source status and acceptance boundaries are recorded in §0.2.7.

> **Current Owner decision (2026-11-25):** [Strategy Authority](STRATEGY_AUTHORITY.md), [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection), [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) and [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md) supersede earlier strategy-owned finance/LAB absolute authority and no-account-ARM interpretations. No production acceptance implied.
>
> **2026-11-26 Python-native intake (supersedes MQL5-default readings of §7):** the authoring and intake unit is the Python-native Strategy Package. The only accepted sequence is inert verification (no code execution) → reviewed pin/seal approval in `deploy/strategy-package-pins.json` → verified load of exactly those pinned bytes → SHADOW instance → scanner and executor ACK. MQL5 `.mq5`/`.ex5` source, binary hashes and Model-4 real-tick evidence belong only to a legacy MQL5-derived LAB handoff; they are not the default package format and are not read at runtime.

---

## 0. Cutover state — implemented 2026-11-16

**HISTORICAL RECEIPT ONLY.** The following counts, modes, test results and implementation assertions describe that dated cutover, not the current schema3 template or runtime. Current inventory is derived from source/registry via [Strategy Catalog](STRATEGY_CATALOG.md).

The V3 cutover is implemented in the 2026-11-16 resolve-everything series (v1/v2 deletion in `e447700`, frozen V3 manifest in `80e9abd`, state recorded in `1c0006f`). The commit hash previously cited here (`9a508e4`) does not exist in current Git history — it was lost in the 2026-11-16 history rewrite.
What is done:

- **Single engine (§1, §10.1 steps 1–2, 7):** `src/forex_ai/integration/engine.py`
  no longer imports V1/V2 evaluators; `production_strategy_bindings()` goes
  through the V3 registry only. The legacy `STRATEGY_EVALUATORS` tuple is
  replaced by the registry-backed `strategy_evaluators()` research helper
  (canonical plugin ids only, no `*_m5`/`*_v2`/`*_v1` aliases).
  `scripts/run_1000_days*.py` are ported to it; `scripts/run_real_oos.py`
  is retired as a loud stub (its V1 strategies no longer exist and have no
  V3 counterpart — the script was already unimportable at HEAD).
- **Schema 3 (§8.1, §10.1 step 6):** shipped `config/strategy.yaml` and
  `config/strategy.last-good.yaml` are `schema_version: 3` with all 16
  instances explicit `run_mode: shadow` and no `enabled` key. The compiler
  (`strategy/config.py`) rejects `observe` in schema 3 and never backfills
  a missing strategy in schema 3 (missing = explicit absence; a missing
  REQUIRED strategy fails compilation loudly). Schema 1/2 legacy behavior
  (observe alias, backfill as observe) is unchanged.
- **Owner API (§8.1):** `change_strategy_mode` and `change_instance_config`
  accept `trade`/`shadow` (and legacy `observe` for schema <3 files; the
  compiler is the authority). New instances default to `shadow` on
  schema >= 3. Schema-3 writes drop the legacy `enabled` key.
- **SHADOW simulation (§6.2):** `DecisionOrchestrator.scan()` wires
  `ShadowSimulator` into the SHADOW path: a SHADOW candidate opens a
  virtual trade (volume = `candidate.proposed_volume` or 0.01) and open
  virtual positions are resolved against the latest closed decision-TF bar
  on every scan; simulator failures are logged as `SHADOW_SIMULATION_FAILED`
  audit events and never break a scan. OBSERVE bindings get no virtual trade.
- **LAB importer (§7):** `lab_importer.resolve_source_bytes()` resolved the frozen source (explicit `source_path`/`frozen_source_path` or a sibling `<ea_name>.mq5`); a claimed `source_sha256` with no resolvable source was a hard failure. The shipped CLI `scripts/import_lab_package.py` was retired with schema-3 on 2026-11-25; the current intake path is the pinned Python package in §0.2 (this bullet is historical).
- **ATR (§3.2):** SMA kept for the 16 ported plugins (decision in §3.2).
- **V1/V2 deletion (§10.1 step 8, done 2026-11-16):** `strategy/v1/` (3 files)
  and `strategy/v2/` (19 files) deleted; zero v1/v2 imports remain in any
  `.py` file. Tick replay loads the frozen V3 catalog, calibration scripts,
  research files and tests migrated. The v3 == v2 parity proof survives as
  SHA-256-verified golden snapshots in `tests/fixtures/v2_golden/`
  (`tests/v2_golden.py` verifies the payload hash on load). `_private/`
  frozen manifests still pin v2 sources and fail closed until regenerated.
- **Dashboard UI (§8.1, done 2026-11-16):** `RunMode` / `AppliedMode` are
  `"trade" | "shadow"`, all coercion and fallback points render shadow,
  package.json was 0.2.0 at the time (0.2.11 at HEAD 115b15a), and the UI
  suite was green (78/78) after a real `vite build` regenerated `dist/`.
  The suite has since grown (34 `*.test.*` files under `dashboard/ui/`)
  and has not been re-run green at current HEAD.

At that historical cutover, V1/V2 deletion and the dashboard UI work were recorded as done. This does not close Phase 0 migration, certificates or current acceptance.
- **High gap 1 (second financial authority) is a parallel fix** and is not
  covered here; see `STRATEGY_AUTHORITY.md`.

---

## 0.1. Danh mục và tên hiển thị chiến lược (Owner decision, 2026-11-23)

**Hai nhóm cấp cao** (phân loại hiển thị/điều hướng, không thay quyền runtime):

| Nhóm | Tiểu nhóm hiển thị |
| --- | --- |
| A · Built-in / Public | A1 Trend Following; A2 Mean Reversion; A3 Breakout / Momentum; A4 Độc lập |
| B · Mei-Quant-LAB | Thuật toán/instance có nguồn gốc LAB |

Xem [Strategy Catalog](STRATEGY_CATALOG.md) để tra danh mục hiện hành. Nhóm hiển thị không thay thế reviewed pin, scope hay mode thực tế.

**Quy tắc tên hiển thị:** `<SYMBOL> <Strategy Name> <Decision Timeframe>` (ví dụ `XAUUSD Ichimoku MTF M15`, `XAUUSD Range Liquidity Trap M15`). LAB dùng `MQL - <SYMBOL> <Strategy Name> <Decision Timeframe>` (ví dụ `MQL - XAUUSD Pullback Fortress M15`). **A4 chỉ hiển thị `Macro Fundamental` hoặc `Super Nova`**, không bắt buộc cặp tiền hay timeframe. Không lấy hậu tố broker `m/c` vào tên canonical.

**Nguồn dữ liệu:** chỉ lấy SYMBOL từ `symbols` đã cấu hình trên **instance** và timeframe từ `decision_timeframe` thực tế. Một cặp tiền canonical duy nhất mới đủ điều kiện hiện chứng nhận theo cặp đó. Khi cấu hình thiếu `symbols` hoặc có nhiều cặp, UI báo `SYMBOL UNASSIGNED` / `MULTI-SYMBOL`, không suy đoán cặp research từ universe của plugin, candidate gần nhất hay fallback. Những ví dụ trên là định dạng tên, **không xác nhận** rằng plugin Range Liquidity Trap hiện được cấu hình/đủ điều kiện giao dịch XAUUSD.

Quy hoạch chỉ đổi **presentation label, nhóm hiển thị và phạm vi certification trên UI**; `strategy_type`, `instance_id`, plugin metadata, bản nghiên cứu/certification ID, source fingerprint, phiên bản, chiến lược/risk và lệnh đang chạy **không đổi**. Đổi `symbols` thực tế phải qua Owner instance-config CAS và kiểm tra eligibility/broker separately; không tự viết vào `config/strategy.yaml` khi đổi tên UI. Research-only plugin khác (ví dụ Kronos) nếu tồn tại được để ở `A · Public research (chưa phân loại)`, không giả vờ thuộc A4.

---

**Owner retirement (2026-11-24):** Adaptive Grid DCA (including legacy alias) is removed from the current registry, bundled strategy config, entry adapters and controls. Prior 16-plugin parity/research passages are historical. Preserve immutable historical evidence and guarded legacy reconciliation; before upgrading any deployed runtime, verify no outstanding Grid intents, claims, reservations, pending orders, positions or baskets and explicitly migrate old config. No auto-close, reassignment, data deletion or deployment implied. Macro Fundamental uses percentage risk_budget (default 2% current equity/entry); Super Nova fixed lot unchanged.

## 0.2. Strategy Package lifecycle policy — Owner-approved direction (2026-11-25)

**Normative Phase 0 target.** Owner approved symbol isolation, complete Strategy Packages and the schema-4 staging direction, and requested explicit add/remove policy. This section supersedes the older single-file authoring, central ID list, cross-symbol instance override and mandatory-type/backfill conventions below **for the new package runtime**. Historical schema 1–3 and the 2026-11-16 cutover remain source/history compatibility, not the standard for new packages. It does not change the financial authority in [STRATEGY_AUTHORITY.md](STRATEGY_AUTHORITY.md), confer live permission or declare Phase 0 accepted.

### 0.2.1 Authority and ownership

| Component | Owns | Must never do |
| --- | --- | --- |
| Strategy Package | Exact canonical instrument/decision TF; Alpha, entry/exit/invalidation, SL/TP geometry, native management proposals, original typed defaults/evidence, required data/clock | Direct broker calls, credential access, financial-limit bypass, ledger mutation, self-certification or auto live activation |
| FX-AI Core | V3 Registry, orchestration, explicit broker mapping, shared data/history, Owner-controlled financial profiles, sizing/admission, atomic reserves, execution and reconciliation | Guess scope, substitute strategy, edit Alpha/geometry/original preset, bypass limits or change ownership |
| Mei-Quant-LAB | Research, frozen source/preset/data/economic evidence, certification and parity specification | Grant FX-AI TRADE permission or make an unreviewed Python adapter trusted |
| Owner | Approves trusted release/migration and chooses installed instances and operating modes via supported controls | Installation/registration is not a TRADE selection; technical validation cannot be bypassed by a display label |

Financial authority follows [Strategy Authority](STRATEGY_AUTHORITY.md); the former LAB exemption is superseded. Capital V2/profile implementation and migration still need WP acceptance/authorization. Qualified instance permission follows [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection). Intake is not TRADE.

### 0.2.2 Directory and immutable identity

Logical package root: the implementation uses `deploy/strategies/`, copied and hashed by the existing release installer. The separate `deploy/strategy-package-pins.json` is the reviewed release allowlist; example package names below are not certified or installed strategies.

```text
strategies/
  XAUUSD/
    M15_Supertrend_Stochastic/
      manifest.yaml
      strategy.py
      parameters.py
      config.yaml
      tests/
      evidence/
    M5_Macro_Fundamental_Event/
      ...
  BTCUSD/
    M15_Squeeze_Breakout/
      ...
  EURUSD/
    M15_Example/
      ...
```

- One package identity = one canonical instrument + one decision timeframe + stable unique strategy ID and version. Use unambiguous package IDs for independently qualified variants; the folder name aids validation, never grants authority. The same Alpha algorithm can be reused through reviewed shared pure libraries, not duplicated engines. XAUUSD/M15, EURUSD/M15 and XAUUSD/H1 are different package qualifications even if their evaluator shares source. M15 may consume H1 context, but cannot decide on an H1 clock under an M15 identity.
- `manifest.yaml` v1 staged fields: `schema_version`, `strategy_id`, `version`, `instrument`, `decision_timeframe`, `signal_clock`, `files` (exact relative-path→SHA-256 inventory). The current staging inspector accepts closed_bar packages only. A tick or special context capability needs supported contract and tests; it must not be silently converted to closed_bar or a market-only strategy.
- `strategy.py` implements existing V3 BaseStrategy and declares matching metadata; `parameters.py` defines strict typed schema; `config.yaml` contains the immutable original `parameters` mapping including decision timeframe; `tests/` and `evidence/` are mandatory. All execution-relevant source/dependencies, original preset and evidence must be independently reviewed and pinned in the release. Current v1 verifies package-file inventory; shared/dependency/release sealing and certification binding are still implementation gates. Private LAB adapters retain existing private trust/certificate rules; no private source/evidence in public releases.
- Package fingerprint = hash of exact manifest bytes committing to the verified file digests. Preset fingerprint = SHA-256 of original config bytes. Effective config fingerprint binds instance, strategy/version, canonical instrument, decision TF, typed inputs and package/preset fingerprints. Account-scoped ownership and exact broker-symbol mapping accompany the candidate/intent receipt. Do not rewrite historical identity, reset quotas/HWM or make a config change indistinguishable from the old revision. The full dependency, release, evidence and future Operating Profile lineage must also be retained.
- Original preset read-only; never edit certified file or overwrite a version to change Inputs. Schema4 stores separate typed/fingerprinted `operating_profiles` by instance. Financial-only per [Strategy Authority](STRATEGY_AUTHORITY.md); indicator/signal/SL/TP/exit, scope/version/preset origin remain immutable via risk controls. Initial SHADOW and later explicit qualified TRADE follow Runtime Policy. Full financial/worker/certificate migration acceptance remains open.

### 0.2.3 Add / install / activate

| Step | Required action and result |
| --- | --- |
| Author | Create one scoped package under the matching instrument/TF folder; implement only its strategy-specific evaluator/parameters, tests and evidence. Reuse shared Core APIs. |
| Qualify | Verify exact source and dependency provenance, symbol, decision clock/TF, normalized preset, research and runtime compatibility; validate LAB certificate/parity when relevant. Metadata or a Gold backtest is not EURUSD qualification. Missing or conflicting evidence stays unavailable for TRADE. |
| Inspect | Bounded inert manifest parse before executing code; reject duplicate/unknown fields, unlisted/missing file, traversal, symlink, hash drift, reserved/retired ID, folder/metadata/preset mismatch, unsupported capability and duplicate identity/version conflict. Hash is integrity, not trust or certification. |
| Register | Load only reviewed release-pinned bytes from an independently approved pin source; validate typed metadata and register in the existing V3 Registry. Unpinned folders may be reported in inert discovery, never imported. No arbitrary module path in Owner/YAML input, no directory import per tick, no source self-approval. |
| Configure | Catalog availability is not an account instance. Owner creates a unique instance referencing exact package/version/fingerprint and account mapping, initially SHADOW. Preserve all unrelated selections; no mandatory unrelated strategy types, no silent backfill, no default TRADE. |
| Apply | CAS with expected revision and instance fingerprint (NEW for creation), durable config/audit barrier, serial worker switch and actual scanner/executor ACK. Show desired/saved/applied/effective/readiness separately; saved is not applied, ACK is not broker fill. |
| Trade | After the package is qualified and the runtime/release supports it, Owner selects TRADE once through the normal mode control; fresh pre-send identity, scope and execution guards still apply. No forced dwell or extra manual approval per entry. Current source supports explicit TRADE under entry guards; new instances start SHADOW. No production activation follows from source support. |

A normal new strategy using existing data/execution capabilities must not require edits to Core ID lists, type-based symbol routing, history tables, generic sizing/execution code or hardcoded UI rows. Only the scoped package and reviewed release/catalog pin and explicit instance selection should change. A genuinely new shared execution capability requires a separately reviewed Core change, never a one-off bypass.

### 0.2.4 Scope and performance invariants

Enforce matching instrument, decision TF/clock and identity at package inspection, instance binding, market scheduling/evaluation, candidate/admission and fresh pre-send. Canonical instrument resolves through the verified account-specific broker mapping; market, tick, contract, candidate and request must agree. Reject missing/multiple/mismatched scope and stale fingerprints before admission/send. No cross-symbol fallback, alias guessing, BTCUSDT→BTCUSD conversion, fallback to an unrelated timeframe, or importing a strategy based on a display label. An instrument without a qualified selected package can still have market display and existing-position protection, but no new entry from another instrument's package. All evaluation modes obey technical scope.

Use an immutable applied catalog indexed by instrument + decision TF/clock, batch compatible history, reuse shared pure indicators with correct data/parameter fingerprints. Validate content at install/revision boundaries, not per tick; deterministic execution checks stay lightweight, no AI decision in technical identity or sizing calculation. Measure Latency (p50/p95/p99) and Scalability under increasing packages before release; no unmeasured SLA.

### 0.2.5 Change / upgrade / rollback

- Parameter changes use the approved typed instance/profile controls, never editing Original Preset. In schema4 staging, changing original parameters or symbol is rejected. Changing instrument/decision timeframe or execution semantics requires the matching independently qualified package/version, not a relabel.
- Seal new code/version and dependency pins; verify parity/evidence as applicable; preview exact affected instances, modes and unresolved exposure; switch by explicit Owner-authorized CAS and serial worker revision/ACK. No mutable in-place overwrite, arbitrary importlib.reload, auto-upgrade, mass activation, mode reset or interruption of in-flight broker mutation. Unaffected instances remain unchanged.
- Old unsent candidates/approvals cannot be executed under new fingerprints; re-evaluate future decisions or use existing explicit expiry/rejection and proven-unsent reservation release rules. In-flight/UNKNOWN/open/partial orders retain frozen origin identity, policy and exposure, never migrate ownership or replay an unknown send.
- Rollback restores a verified compatible predecessor with explicit revision/audit and actual worker ACK, without duplicate sends, automatic mode promotion or resurrecting retired/revoked entry eligibility. If revision or audit cannot be reconciled, block affected new entries and expose the recovery condition. Preserve protection/reconciliation.

### 0.2.6 Disable / remove / retire — separate operations

| Operation | New evaluations | New live entries | Existing orders and positions |
| --- | --- | --- | --- |
| TRADE → SHADOW | Continue simulation | Stop | Protection/reconciliation continue |
| Remove/pause instance from active set (target lifecycle) | Stop for that instance | Stop | Preserve frozen origin and manage/reconcile |
| Retire a package/type (Owner decision) | Stop all affected entry evaluation | Block all affected ENTRY paths, including aliases/stale approvals | Legacy-only protected handling until resolved |
| Physical uninstall (after positive drain) | None | None | Only after no required runtime/exposure references; archive historical identity and receipts |

PAUSED, DRAINING, ARCHIVED, RETIRED, INVALID and UNAVAILABLE are lifecycle/readiness states, **not extra trading modes**. Local schema4 staging implements logical add/pause/resume/remove/retire through the existing Owner instance-config endpoint; Remove enters DRAINING and retains frozen origin. ARCHIVED and physical uninstall remain target gates requiring positive drain and release migration, not available operations.

1. Preview the exact instance/package/version, active/last-good references, pending intents/orders, unresolved sends/UNKNOWN, partial fills, positions, claims, baskets, reservations, and handlers required for recovery. Explicit Owner authorization scopes the affected objects.
2. Fence affected **new ENTRY** and remove from active evaluation through a durable revision; do not disable global workers, close/cancel/modify real orders, change SL/TP, ARM/DISARM or release exposure merely because an instance is removed. Existing protection/reconcile/CLOSE/CANCEL follows its independently authorized lifecycle. Preserve an exact old version or reviewed reduce-only handler where needed; do not leave the retired entry evaluator callable.
3. Drain with positive broker and journal evidence; ACK is not fill/close and UNKNOWN is not free exposure. No forced liquidation, fabricated closure, reservation reset, reassignment, deletion of journal rows, or bypass of an unresolved order. Keep the previous compatible deployed artifact until a safe replacement is proven.
4. Archive original immutable package/preset/effective revision, certification/evidence references, mode history and ownership. Physical removal is allowed only after confirming no active/last-good/worker/recovery reference requires its executable code and all unresolved exposure has been reconciled. Retain financial records and historical provenance.
5. After removal verify clean discovery, correct remaining catalog, no unintended backfill, no stale ENTRY, restart/rollback and unaffected protection. Hard-retired Adaptive Grid DCA and its aliases cannot return through discovery/import/rollback; RET-01 drain/migration remains required. Never use file deletion as the first removal step.

### 0.2.7 Current source versus acceptance (2026-11-25)

Source status refreshed 2026-11-26. Earlier empty-pin/schema3 staging was historical, not the current tree. This section describes source and acceptance boundaries, not deployment.

- `strategy/package_manifest.py` verifies exact manifest/file hashes; `strategy/v3/package_loader.py` loads verified approved bytes in isolated module namespaces (trusted Python, not a security sandbox). Registry validates exact package identity/metadata/scope/preset, one version per strategy ID at startup. No arbitrary paths; reviewed allowlist is derived from [Strategy Catalog](STRATEGY_CATALOG.md), not an empty scaffold.
- Schema4 compiler consumes exact scoped pinned typed presets, mode/version and separate `operating_profiles`. Bundled and last-good templates start SHADOW; additional packages are not automatically configured. No source template overwrites an installed Owner selection. Full financial/fund/adapter conformance remains partial.
- `strategy/package_release.py`, `release.py`, `scripts/ci_release.py` and `scripts/release_bundle.py` bind reviewed pin-index digest and verify sealed source/package bytes. Manifest-inventoried `evidence/shared_dependencies.json` binds declared shared source/lock bytes, not all installed dependencies. No auto-approval, published-tag rewrite or reseal of damage.
- Runtime initializes verified catalog once per process from actual release root, reuses verified bytes, exact binding and explicit empty configuration. No fallback across schema or managed lifecycle state. Protocol2 ACK covers catalog, active identity/fingerprint/mode, inactive receipts and retired pins. See [Strategy Controls](STRATEGY_CONTROLS.md) for config versus financial ACK.
- Dynamic /api/strategies distinguishes registered/configured/retired, active/paused/draining and actual worker receipt. Owner package_lifecycle preview/confirm uses CAS/audit/ACK, creates SHADOW, resumes only PAUSED, preserves DRAINING/RETIRED origin and tombstones. Add/Resume ACK failure rolls back; stop-like Pause/Remove/Retire retain saved stop pending ACK. Journal reference counts are not positive drain; upgrade/uninstall remain preview-blocked.
- Use the current [Strategy Catalog](STRATEGY_CATALOG.md) for package availability. Pin integrity is not economic qualification. Preserve the exact original preset and any LAB research evidence separately from [package entry authority](STRATEGY_CERTIFICATE_POLICY.md). No automatic TRADE or changed-profile performance inheritance.
- Ordinary cutover preserves prior pins and permits reviewed additions only. Installed pin changes use the separately documented [opt-in release upgrade and rollback](UPDATE_RUNBOOK.md#installed-package-upgrade-explicit-operator-opt-in), with positive drain and SHADOW for affected instances. The lifecycle API still previews upgrade/uninstall only. First schema migration and physical removal are not implied by that path.
- Still required: installed dependency closure, evidence-backed migration, real worker financial ACK, adapter parity, positive drain and installed rollback acceptance, universal independent SHADOW and real research projection, full backend/UI/browser/installer acceptance. Do not deploy a half-migrated tree; Owner policy approval does not authorize Git/release/live actions.

---

## 1. V3 Architecture — One Strategy Engine; No V1/V2 Runtime

### 1.1 Ownership and data flow

```text
Mei-Quant-LAB [Research / frozen StrategyPackage + evidence + hashes]
                         |
                         v
FX-AI LAB Importer [validate manifest, integrity, compatibility, parity]
                         |
                         v
V3 Registry [plugin ID/version + typed parameters + declared capabilities]
                         |
          +--------------+--------------+
          |                             |
    Config Instances               History Planner
    params/symbols/mode            grouped closed bars/ticks
    schedules/revision                     |
          |                             v
          +--------> Session Gate --> Pure Evaluator
                                       |
                                       v
                              CandidateEnvelope + Evidence
                                       |
                        +--------------+-------------+
                        |                            |
                     SHADOW                        TRADE
                 simulated fills             execution integrity
                    PnL/report                      |
                                                   v
                                           Existing MT5 execution
                                             -> order_send
```

1. **LAB** researches and certifies; **FX-AI** integrates and operates.
2. A LAB certificate is not a Python implementation and never automatically means TRADE.
3. One source of strategy type definitions, one Registry, one configuration compiler and one evaluated-candidate pipeline. **No V1/V2 engine, compatibility shim or alias-driven parallel execution path** survives the V3 cutover.
4. Shared data, lifecycle, ownership and broker integrity support execution. FX-AI resolves financial profiles and limits per [Strategy Authority](STRATEGY_AUTHORITY.md); strategy owns Alpha and management geometry. No second financial authority inside package.
5. Strategy plugins may produce candidates but **never own broker credentials, call `order_send` or mutate execution journals directly**.
6. **One scoped Strategy Package per independently qualified instrument/decision timeframe** is the new authoring unit (§0.2). Common math, session and runtime infrastructure remain reusable libraries; multiple instances may reference the same exact pinned package. The old single-file plugin layout below is legacy V3 compatibility.
7. Frozen strategy identity must include strategy ID, plugin version, instance ID, configuration fingerprint and, for LAB imports, certification/evidence identity.

### 1.2 Directory layout — historical V3 single-file cutover (see §0.2 for new packages)

```text
src/forex_ai/
├── market/
│   ├── indicators.py          # The existing shared technical-indicator library
│   └── smc.py                 # The existing market-structure library
├── strategy/
│   ├── contracts.py           # Shared, version-neutral market/strategy candidate types
│   ├── config.py              # Strict strategy.yaml schema_version: 3 compiler
│   └── v3/
│       ├── __init__.py
│       ├── base.py            # Minimal plugin interface/decorator
│       ├── registry.py        # Approved plugin discovery; unique ID/version
│       ├── session.py         # Per-plugin/per-instance timezone/session evaluation
│       ├── history.py         # Requirements aggregation and bounded data sharing
│       ├── lab_importer.py    # Certified package intake; NOT a blind MQL5 translator
│       ├── simulator.py       # Execution simulation; independent signal SHADOW applies in all modes
│       └── plugins/           # One strategy algorithm per Python file
│           ├── supertrend_stochastic.py
│           ├── supertrend_volume.py
│           ├── smc_pro_fvg.py
│           └── ...
```

Do not add a duplicate `strategy/common/indicators.py` facade merely to re-export `market/indicators.py`. Shared model names can be moved to `strategy/contracts.py`; old `strategy/v1/contracts.py` must not remain as a shim.

### 1.3 Explicit current-versus-target distinction (historical 2026-11-14 baseline)

At the inspected 2026-11-14 baseline, `strategy/config.py` had schema version **1** and `observe/trade`; evaluator routing was hard-coded in `integration/engine.py`; shared contracts lived in `strategy/v1/contracts.py`; plugin algorithms and `session.py` lived in `strategy/v2/`. That snapshot is superseded: V3 Registry, package loader, LAB package intake and SHADOW simulation now exist in source, and the current compiler is schema-4. Do not read this paragraph as the current tree — use §0.2.7 for current source status and acceptance boundaries.

---

## 2. Strategy Evaluator Contract — Self-Describing (packaged under §0.2)

A strategy plugin must declare **identity, parameter schema, data requirements, signal clock, symbol/capability scope and default trading sessions**, plus a deterministic evaluator. It must not require engineers to edit an independent type map, history planner, symbol allowlist and evaluator tuple whenever adding a new algorithm.

### 2.1 Plugin interface — implemented contract (decorator and registry live; pseudocode illustrative)

`register_strategy` / `BaseStrategy` / typed `parameter_model` exist in `strategy/v3/base.py` and are consumed by the V3 Registry; the package loader executes only verified package bytes. The shape below is illustrative, not a new requirement.

```python
from datetime import datetime
from pydantic import BaseModel, Field
from forex_ai.strategy.contracts import MarketSnapshot, StrategyConfig, StrategyResult
from forex_ai.strategy.v3.base import BaseStrategy, register_strategy

class LondonBreakoutParams(BaseModel):
    decision_timeframe: str = "M15"
    lookback: int = Field(default=120, ge=20, le=1000)
    target_r: float = Field(default=2.0, gt=0)

@register_strategy(
    strategy_id="london_breakout",
    version="3.0.0",
    parameter_model=LondonBreakoutParams,
    symbols=("XAUUSD",),
    signal_clock="closed_bar",
    trading_session={
        "timezone": "Europe/London",
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "windows": [{"start": "08:00", "end": "11:30"}],
    },
)
class LondonBreakout(BaseStrategy):
    def history_requirements(self, params: LondonBreakoutParams) -> dict[str, int]:
        return {params.decision_timeframe: params.lookback, "H1": 100}

    def evaluate(
        self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime
    ) -> StrategyResult:
        # Deterministically return NO_SETUP or a valid CandidateEnvelope.
        # No MT5 calls, broker writes, file I/O or authorization changes here.
        ...
```

The decorator returns the registered class and its metadata; `StrategyResult.no_setup()` / `StrategyResult.from_candidate()` are the concrete constructors in `strategy/contracts.py`. `MarketSnapshot.has_bars()` exists. Do not copy other historical helper names into a package as if they were available — verify the current source before use.

### 2.2 Registration and instance rules

- **Legacy V3 discovery** scans the allowlisted, installed `v3/plugins/` directory. New packages use the independently pinned release and verified registration in §0.2; never arbitrary code supplied by a YAML `module` or uploaded path.
- Register `(canonical_strategy_id, plugin_version)` deterministically; duplicate/conflicting declarations fail startup for that strategy. The Registry exposes one chosen installed version per instance and metadata fingerprint.
- Parameter validation uses a strict typed model: unknown keys, invalid bounds, missing required timeframe/symbol/indicator inputs or unsupported execution capabilities **fail explicitly**, never default to TRADE or approximate a signal.
- Strategy type/package and strategy **instance** differ. Multiple instances can reference the same exact pinned package/instrument/decision TF with distinct approved financial Operating Profiles. Alpha remains frozen; schema4 staging uses original preset. Unique instance/effective fingerprints preserve lineage; other scope needs distinct qualification.
- A plugin can declare required features such as market order, limit order, multi-leg, session requirements, minimum lookback and signal clock. Unsupported semantics must return `UNSUPPORTED_CAPABILITY`, not silently become a different trading strategy.
- The Registry never implicitly adds a new strategy to live trading. New instances start `SHADOW`.

### 2.3 Pure evaluator output

The evaluator receives an immutable market snapshot, immutable typed config and explicit timezone-aware `now_utc`. It returns `NO_SETUP` (with reason/evidence) or a complete `CandidateEnvelope` with symbol, direction, entry, SL, TP, generation time, expiry, instance identity and strategy fingerprint. Candidate validation must reject nonfinite numbers, incorrect price geometry, unsupported symbol/contract and inconsistent timestamps.

Do not compute indicators using data later than the evaluation timestamp; no future candles, partial hindsight bars or mutable global signal state. Strategy-specific market/tick behavior is defined in its metadata and parity evidence.

---

## 3. Shared Indicators, SMC & Mathematical Parity

### 3.1 One library, parameterized functions

Reuse `src/forex_ai/market/indicators.py` and `src/forex_ai/market/smc.py`. Each function takes an explicit data window and numerical parameters; no strategy-specific hidden global settings. The library must remain independent of SHADOW/TRADE, MT5 order sending and dashboard state.

**Already present in `market/indicators.py` at the reviewed baseline** (verify exact signatures/types before using): SMA, EMA, KAMA, SuperTrend, linear regression, Ichimoku, Parabolic SAR, RSI, stochastic, StochRSI, MACD, CCI, ATR, Bollinger Bands, Keltner Channels, Bollinger Squeeze, Choppiness Index, session VWAP, volume Z-score, MFI, DMI/ADX, trend-state and efficiency.

**Already present in `market/smc.py`:** `detect_swing_points`, `detect_fair_value_gaps`, `detect_order_blocks`, and `classify_structure_interaction` (the latter can classify liquidity sweeps). A standalone `detect_liquidity_sweeps` or `detect_trendlines` API must **not** be marked implemented until actually added. The earlier list of “28 ready-made APIs” was an architectural inventory, not proof that all 28 named signatures exist.

For each indicator publish: exact Python name/signature and return type; initialization/warmup; smoothing convention; price source; missing-bar behavior; numerical precision; and any MQL5 correspondence. Do not create a second divergent implementation for strategy V3.

### 3.2 Critical parity defect at the baseline: ATR

At baseline, `market/indicators.py:143–152` calculates **SMA of the last N True Ranges**; `rsi()` uses Wilder-style recursive smoothing. The two are **not equivalent to a general Wilder RMA ATR**. The old document mandated Wilder ATR but the code did not implement it.

V3 must define explicitly the canonical ATR mathematical convention for each LAB-certified strategy, including seed and warmup. If the LAB model uses Wilder ATR, implement and test that variant; if it uses a different MT5/iCustom indicator variant, do not silently substitute one for the other. Version the formula whenever behavior changes. Historical signals and strategy fingerprints must reflect the algorithm revision.

**Parity gate:** replay frozen LAB test vectors containing real closed bar/tick inputs, parameter and indicator fingerprints; compare direction, timing, entry, SL/TP and invalidation. Use an explicit tolerance appropriate to the instrument tick/price precision and indicator math; do not impose `1e-6` as a universal pass criterion or claim all MT5/EA output is bit-identical.

**Decision (V3 cutover, 2026-11-16): SMA is the canonical ATR for the 16 ported plugins.** Protocol §10.1 step 2 requires each ported plugin to keep identical reviewed V2 semantics, and the parity evidence asserts v3 == v2 exactly: the signal-authority tests assert it for 10 of the 16 plugins (`ema_ribbon_rsi`, `btc_squeeze_breakout`, `ichimoku_mtf`, `mtf_trend_continuation`, `supertrend_cci`, `supertrend_pinbar`, `supertrend_stoch_rsi`, `supertrend_volume`, `supertrend_stochastic`, `keylevel_breakout`), and `tests/test_strategy_v3_plugin_parity.py::test_v3_matches_v2_for_remaining_plugins` asserts the same for the remaining 6 (`adaptive_grid_dca`, `macro_fundamental_event`, `pro_volatility_expansion`, `range_liquidity_trap`, `smc_pro_fvg`, `super_nova`), with one documented diagnostic-only exception (`pro_volatility_expansion` adds a `min_required` key to its `INSUFFICIENT_CLOSED_BARS` evidence); switching the smoothing would change every reviewed signal, so the port keeps `atr()` with its SMA default. `atr_wilder()` exists, is tested, and is the convention for future LAB-ported plugins whose LAB model specifies Wilder ATR — the choice is recorded per plugin in its parity contract. Guard tests: `tests/test_strategy_v3_plugin_parity.py::test_no_v3_plugin_references_atr_wilder` asserts no v3 plugin references `atr_wilder`, and `test_v3_matches_v2_for_remaining_plugins` asserts v3 == v2 for the remaining 6.

### 3.3 Causal input semantics

- `signal_clock: closed_bar`: decisions run only on confirmed, correctly timestamped closed bars.
- `signal_clock: tick`: decisions can use current bid/ask/tick data when the strategy declares it and the LAB parity contract covers it. Historical bars still cannot include future information.
- Source snapshots include correct timezone and broker-symbol mapping. Missing/stale/incomplete inputs lead to `NO_SETUP/DATA_UNAVAILABLE`, not fabricated values.
- Indicators needing more history must declare warmup; no implicit truncation that changes the LAB signal.

---

## 4. History Planner, Multi-Timeframe Data & Composite Caching

### 4.1 History from plugin metadata

The orchestrator asks each active strategy instance for its history requirements. It groups requests by broker account, normalized symbol, timeframe and compatible input policy; fetches the **maximum required bar count once** for each group and provides immutable windows to the evaluators.

Example: three instances need XAUUSD M15 counts 100, 200 and 500. Fetch the 500-bar consistent snapshot once, then supply the required slices. Requirements can include several timeframes per plugin. Refuse stale/missing histories; do not silently pass shorter arrays.

### 4.2 Shared indicators without cache contamination

Pure functions may reuse calculated indicators when the **complete input identity** matches. Minimum in-process key:

```text
(
  data_fingerprint,          # exact canonical bars/ticks + boundaries
  indicator_name,
  indicator_algorithm_version,
  canonical_parameters      # e.g. period=5 is different from period=50
)
```

The snapshot/fingerprint must distinguish different broker sources or adjusted datasets even when symbol, timeframe and last-bar timestamp match. Canonicalize decimals, sort parameter keys and include relevant price/volume choice. A fast local cache **scoped to one evaluation batch** is enough for V3 initially; bounded capacity, observable hit rate and explicit invalidation on new snapshot or indicator-version change. **No distributed cache or extra database service** is required.

Do not promise “0 ms CPU” or guaranteed Scalability improvements without benchmark receipts; optimize only repeated computations that measurement identifies.

---

## 5. Trading Session — Per-Plugin Declaration, Per-Instance Override

### 5.1 Shared location and ownership

**`src/forex_ai/strategy/v3/session.py`** is the single session evaluator. Plugins **declare** their schedules; the Strategy Registry/Config Loader resolves them; the common engine applies them. No duplicated `check_session_filter()` in every algorithm, and no hard-coded “21–22 UTC always blocked” rule for all symbols.

Precedence:

1. An instance's `session` override in `strategy.yaml`.
2. The plugin's default `trading_session` metadata.
3. When no custom session exists, market/broker's actual trade-open calendar.

### 5.2 Session schema — declared metadata contract

`strategy/v3/base.py` already carries `signal_clock` and `trading_session` metadata and `strategy/v3/session.py` exists; the schema below is the expected declaration shape. Verify current resolver/consumer parity before claiming per-instance override is fully accepted.

```yaml
session:
  timezone: Europe/London
  days: [mon, tue, wed, thu, fri]
  windows:
    - {start: "08:00", end: "11:30"}
    - {start: "13:00", end: "16:00"}
```

- Use IANA timezone identifiers, not a permanent UTC offset. Convert from timezone-aware UTC and handle DST transitions explicitly.
- Multiple daily windows; `[start,end)` semantics (inclusive start, exclusive end). For overnight windows, define the window as belonging to its start day and spilling into the following local day; e.g. Mon 22:00–Tue 02:00. Validate overlaps and malformed or empty periods.
- For `closed_bar`, the **signal decision timestamp** determines session eligibility. For delayed execution, **recheck new-entry eligibility immediately before order dispatch** to avoid an entry placed after the intended window.
- A pre-existing pending order needs a defined expiry/cancel policy; do not assume that ending the entry window automatically cancels an order already acknowledged by broker.
- **Existing position protection, SL/TP, CLOSE, CANCEL, reconciliation and crash recovery keep operating outside the entry window.** Session controls new-entry admissions, not protective management.
- Valid plugin session + instance settings are resolved once per effective config revision; hot reload replaces the compiled session atomically with that revision.
- Invalid timezone/calendar/window = explicit invalid configuration. Do not fall back to 24-hour trading.

`runtime/market_schedule.py` remains the broker-market calendar layer for cases such as FX weekends and BTC weekend treatment. Plugin session is a strategy choice; broker closure remains a factual execution constraint.

---

## 6. Exactly Two Trading Modes — SHADOW and TRADE

### 6.1 Owner-defined behavior (no hidden approval step)

| Behavior | `SHADOW` | `TRADE` |
| --- | --- | --- |
| Market data, indicators and strategy evaluation | Real inputs | Real inputs |
| CandidateEnvelope/evidence | Produced and journaled | Produced and journaled |
| Entry order via MT5 `order_send` | Never | Eligible after ARM, exact applied TRADE and package-pin/financial/technical checks |
| Fills, SL/TP, outcomes | Virtual simulation, marked hypothetical | Same independent SHADOW plus linked broker orders/deals and reconciliation |
| UI output | SHADOW signals/outcomes/ranking | Same SHADOW coverage plus broker Trade history |
| Mode change | Owner UI toggle -> SHADOW | Owner UI toggle -> TRADE |
| Extra per-entry manual approval/dwell | None | None; existing account ARM/execution and reviewed-package guards still apply |

**TRADE is ordinary strategy-level permission, not broker-fill guarantee.** Account ARM and other guards follow Runtime Policy. Explicit mode takes effect at matching ACK. New/first-applied instances default SHADOW; later ACK does not reset explicit authorized mode.

Account/ENTRY follows [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection) (SSOT-03 decided) and [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md). [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md) remains independent; no per-entry human approval.

### 6.2 SHADOW simulation — a genuine virtual execution path

`v3/simulator.py` consumes candidates and timestamped market data; never invokes the MT5 order API. Model entry fill conditions, spread/bid-ask, lot/tick/contract rules, commission, swap where applicable, slippage assumptions, pending expiration, stop/target precedence and session time. Record **hypothetical** positions, fills and outcomes with exact plugin/instance/fingerprint identity. `shadow_decisions` may be extended or complemented by a virtual-trade journal, but do not mix simulated deals with real `mt5_deals`.

The current independent signal SHADOW contract applies to every emitted candidate in either mode; see [SHADOW Signal Tracking](SHADOW_SIGNAL_TRACKING.md). A candidate alone is **not** a filled trade and must not count as a win or a loss. Virtual PnL is an estimate and must be labeled as such. No mandatory 1–2-week SHADOW period is required before Owner toggles TRADE; forward testing is optional for Owner judgment.

**Historical implementation 2026-11-16 (superseded in source; acceptance open):** `DecisionOrchestrator.scan()` originally wired `ShadowSimulator` into the SHADOW path only. Source now simulates every non-OBSERVE candidate (SHADOW and TRADE) independently of admission, resolving open virtual positions against the latest closed decision-TF bar on every scan, with simulator failures logged as `SHADOW_SIMULATION_FAILED` audit events and never breaking a scan. This is source wiring, not accepted SHADOW/ranking/coverage evidence; see [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md).

### 6.3 Live path and mode transition

- `SHADOW → TRADE`: take effect at applied revision; evaluate subsequent signals in TRADE. Do not retroactively send SHADOW hypothetical entries to MT5.
- `TRADE → SHADOW`: stop **new live entries** once the revision is applied; protective handling of existing real positions/orders continues without interruption.
- Crash/restart: recover last durably applied mode/instance revision and outstanding execution intents; never double-send.
- Plugin owns signal and management logic, never direct broker access. FX-AI applies Owner profile/limits without altering geometry. Preserve broker/account validity, idempotency and explicit technical failure.

---

### 6.4 New-entry gates and selection

At scan and `fresh_revalidate`, `MACRO_EVENT_BLACKOUT` denies new live entries during the configured calendar window (default: 5 minutes before and 5 minutes after a critical event). Missing, invalid, stale or unverified calendar coverage also denies new entries. SHADOW tracking, `missed_setups_v1`, close, reconcile and watchdog continue. Passing the calendar check does not grant financial admission.

Steward mode is separate from strategy mode: `SHADOW_ONLY` records advice; `RANKING_ACTIVE` may change relative priority or return `STEWARD_SHADOW_DEMOTION` without changing the instance's configured mode. See [Strategy controls](STRATEGY_CONTROLS.md) for bounds and expiry and [SHADOW tracking](SHADOW_SIGNAL_TRACKING.md) for audit and feedback.

## 7. Mei-Quant-LAB Importer — Certified Artifact to V3 Instance

LAB owns research hypotheses, its research implementation and evidence (Python-native evaluator/package, or a legacy MQL5 artifact where that is the LAB authority), OOS policy, Monte Carlo and certified frozen sources. FX-AI owns inert package inspection, reviewed pin/seal approval, verified registration, parity, SHADOW simulation and live execution. The LAB handoff is the authoritative research input; do not invent a second competing certificate. FX-AI never executes LAB MQL5/EX5 in the trading process.

### 7.1 Required package contract

The current contract is a self-contained Python package: `manifest.yaml` (identity + exact file SHA-256 inventory), `strategy.py`, `parameters.py`, `config.yaml` (immutable original preset), `tests/` and `evidence/`. Read the LAB manifest fields that apply: `certification_id`, `package_version`, `approval_status`, use authorization, strategy and typed parameter definitions, OOS/policy/evidence hashes, symbol/timeframe/session descriptions and the parity checklist. Verify actual bytes against claimed hashes for every referenced artifact. A legacy MQL5-derived handoff additionally supplies its frozen `.mq5`, source/binary SHA-256, `ea_name`/`.set` bytes and Model-4 real-tick evidence; those are intake evidence only and are never loaded by the Python runtime. Never put broker credentials, accounts or private workstation paths in distributable packages.

### 7.2 Two integration paths

1. **Existing matching package/algorithm:** verify certificate, package/source/evidence fingerprints, compatible parameters/session/capabilities and declared parity → approve the reviewed pin → create a new unique **SHADOW** instance. Preserve LAB provenance.
2. **Entirely new algorithm:** for a Python-native handoff, inspect the frozen package inertly, then pin/seal and register the reviewed bytes; for a legacy MQL5 handoff, the Python evaluator must be authored in FX-AI source (the package `strategy.py` or an equivalently reviewed adapter) and must demonstrate parity against the frozen MQL5 vectors. **Do not pretend code generation of a Pydantic class or a stub adapter has translated the strategy logic.** Register reviewed code in a versioned release, then create the SHADOW instance.

### 7.3 Importer behavior

```text
inert verify of the frozen package bytes (no code execution)
    -> reviewed pin/seal approval in deploy/strategy-package-pins.json
    -> verified load of exactly those pinned bytes
    -> register and create a distinct SHADOW instance
    -> notify both workers, confirm the applied revision
    -> Owner may toggle to TRADE when desired, under Runtime Policy and Certificate Policy
```

Importer shall be idempotent by a canonical combination of certification ID, strategy ID/version and source fingerprint. Conflict and replay must be visible errors; package import must not silently replace existing active instance parameters, risk profiles, broker bindings or current trades.

**CLI/API contract is TARGET V3**, for example:

```bash
fx-ai strategy import --package /path/to/certified.package.json
fx-ai strategy list
```

These are historical illustrative commands; `scripts/import_lab_package.py` (schema-3 importer) has since been retired in favor of self-contained schema-4 Strategy Packages under `deploy/strategies/` and reviewed pins in `deploy/strategy-package-pins.json` (§0.2). **No broker `order_send` is triggered by package staging/loading.** New instances default to SHADOW, and [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection) governs live operation.

Reference: `docs/MEI_QUANT_LAB_STRATEGY_HANDOFF.md`. Synchronized to the V3 cutover 2026-11-18 (importer implemented, V1/V2 paths removed); the **Owner decisions in this Protocol take precedence** for V3.

---

## 8. Multi-Instance YAML, Config Hot Reload and Code Replacement

### 8.1 Historical schema-3 example (not the scoped package schema)

```yaml
schema_version: 3

strategies:
  gold_london_m15:
    strategy_type: london_breakout
    plugin_version: "3.0.0"
    run_mode: shadow
    symbols: [XAUUSD]
    session:
      timezone: Europe/London
      days: [mon, tue, wed, thu, fri]
      windows:
        - {start: "08:00", end: "11:30"}
    parameters:
      decision_timeframe: M15
      lookback: 120
      target_r: 2.0

  gold_london_h1:
    strategy_type: london_breakout
    plugin_version: "3.0.0"
    run_mode: trade
    symbols: [XAUUSD]
    session:
      timezone: UTC
      days: [mon, tue, wed, thu, fri]
      windows:
        - {start: "07:00", end: "10:00"}
        - {start: "13:00", end: "16:00"}
    parameters:
      decision_timeframe: H1
      lookback: 200
      target_r: 2.2
```

This historical schema-3 example illustrates the old same-type/different-timeframe model. It is not valid authoring guidance for scoped packages: M15 and H1 require separate independently qualified package identities (§0.2). The `trade` instance shown is illustrative, not permission to trade. New instances begin `shadow`.

A strict compiler validates `schema_version: 3`, known installed type, plugin version, typed parameters, session, symbol compatibility and uniqueness. No `enabled: true/false` boolean masquerading as a trading mode; no `observe` alias in the V3 runtime.

### 8.2 Hot reload — only where it is effective

| Change | Required behavior |
| --- | --- |
| Add another instance of a registered plugin | Owner config CAS → revision persisted → worker reload/ACK; no whole-system restart |
| Change inputs/session | Approved typed operating profile, CAS and worker ACK; schema4 staging locks the original preset. Symbol/decision TF changes require the matching qualified package, never an in-place alias override |
| Toggle SHADOW ↔ TRADE | One Owner UI toggle, persisted CAS and worker ACK; next signals follow selected mode |
| Install new plugin code or replace implementation | Versioned code artifact and controlled **strategy worker** replacement; no arbitrary runtime `importlib.reload` mid-send |
| Remove an instance (target) | Guarded lifecycle in §0.2.6; stop affected new evaluations/ENTRY, preserve frozen protection and audit |

Reuse existing `strategy/config_transaction.py`, Owner CAS mechanisms and worker notifications where possible. A saved YAML file alone is not evidence that every worker has applied it. On invalid config/hot reload failure, keep last-known-good revision, display error and do not accept new entries under an unacknowledged mode.

**No heavyweight distributed plugin supervisor or new external service is required** for initial V3. Target low operational Latency through a single batch data planner and isolated, versioned worker code changes.

---

## 9. Remove, Replace and Retire a Strategy Without Losing Orders

“Gỡ chiến lược” must be simple in the UI but correct in the execution lifecycle. The detailed add/remove/retire contract in §0.2.5–0.2.6 governs; this is the lifecycle summary, not a currently implemented generic delete API:

1. Owner removes/disables the instance from the active evaluation set. No new candidate/admission from that instance.
2. Existing pending orders, real positions, unknown broker sends, reservations and unresolved CLOSE/CANCEL operations **retain their original strategy/instance/config fingerprints** in the journal.
3. Existing account-level position management, reconciliation and protective operations still operate. They must not require that the removed signal evaluator remain active.
4. If a specific in-flight protective handler requires old strategy-specific logic, keep only that **version-pinned handler until outstanding exposure is resolved**; never leave the whole legacy V1/V2 strategy runtime as a permanent compatibility shim.
5. Archive immutable manifest/config/certificate and historical trades. Do not delete history to make the plugin registry look clean.
6. Remove obsolete plugin source only when no runtime references remain, then validate type discovery and recovery again.

No extra trading **mode** is necessary: V3 still has exactly SHADOW and TRADE. “Removed/retired” is lifecycle metadata, not a third trading authorization.

Code replacement uses versioned identity and one controlled cutover. Failure restores last-known-good code/config without duplicate broker sends.

---

## 10. V1/V2 Removal, Migration and Definition of Done

### 10.1 Migration sequence

1. Implement version-neutral shared contracts at `strategy/contracts.py`; update their imports in market/advisory/research/risk/runtime/execution, not only strategy files. At baseline **62 source files import Strategy V1**, **20 import Strategy V2**.
2. Implement V3 Registry, plugin contract, strict config V3, history aggregation and session. Move/rebuild each intended live strategy evaluator as one V3 plugin with identical reviewed semantics and frozen parity examples.
3. Integrate V3 with [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) and [Strategy Authority](STRATEGY_AUTHORITY.md); preserve identity, idempotency and single Owner-controlled financial authority. Phase 0 staging gates remain.
4. Add real SHADOW virtual fills and journal; keep all live-deal tables separate.
5. Implement LAB package importer and verified strategy mapping; no blind MQL5→Python translation.
6. Convert effective YAML to `schema_version: 3`, validate each explicit run mode and binding. **Never automatically promote `enabled: true` to live TRADE from a legacy file without evidence of the actual current Owner-selected live mode.** Ambiguous migration starts SHADOW; the Owner can toggle directly to TRADE without a second approval. **Done 2026-11-16:** shipped config is schema 3 with all 16 instances explicit `run_mode: shadow` — the 6 seed-TRADE strategies were never UI-toggled and the deployed-file modes are unreliable evidence of current Owner intent (live journal shows claims across 8 strategies including observe-marked ones), so ambiguous migration started SHADOW per this step.
7. Migrate tests, docs, CI and operational scripts to V3 imports; ensure warmup, symbol scopes, sessions, parity, mode toggles and worker-revision ACK are covered.
8. Remove `strategy/v1/` and `strategy/v2/` **and all imports/aliases/shims**. No runtime silently falls back to them. **Done 2026-11-16:** `strategy/v1/` (3 files) and `strategy/v2/` (19 files) deleted; zero v1/v2 imports remain in any `.py` file; parity proof kept as SHA-256-verified golden snapshots in `tests/fixtures/v2_golden/`.
9. Run fresh-host tests and release with a reversible deployment artifact; verify past positions/journal can be reconciled and closed without loading old strategy evaluators.

**Do not delete or rename old SQL tables solely because their schema names contain `v1`/`v2`.** The requirement is to remove old strategy **source/runtime architecture**, not financial records, account bindings, trades or audit history.

### 10.2 Acceptance matrix

| Gate | Definition of Done |
| --- | --- |
| Single engine | One Registry and compiled config, no V1/V2 source imports at runtime, no fallback alias evaluator tuple |
| Registration | One scoped, trusted Strategy Package supplies metadata, strict schema, warmup, session, preset and evaluator; verified release pin and Registry registration without hardcoded Core strategy IDs |
| Multi-instance | Exact package scope/identity with distinct instance IDs; different instrument/decision TF needs separate qualified package; approved profiles and journals stay isolated |
| Session | UTC/IANA timezone + DST, overnight, multiple windows and weekend broker calendar tested; no entries outside declared windows; protective CLOSE unaffected |
| Indicators/parity | Formula and initial-state conventions match the frozen LAB vectors (especially ATR); no future-bar/tick leakage; no incorrect cross-input cache hit |
| SHADOW | Candidate → virtual fills/PnL/win-rate with realistic costs; **zero calls to `order_send`** in all SHADOW scenarios |
| TRADE | Owner toggles once; applied revision enables strategy-approved MT5 `order_send` without another financial or human approval |
| Integrity | Broker/account identity and idempotency hold; no duplicate send or silent alteration of strategy sizing/risk across retries/restarts |
| LAB | Certified existing evaluator creates SHADOW instance; new evaluator imports only after actual parity; no arbitrary executable code execution |
| Hot reload | New instances, permitted inputs/session and mode applied with revision ACK; scoped package changes use verified versioned replacement and preserve in-flight work |
| Removal | No new entries from removed instances; existing pending/positions/recovery and journal remain correct |
| Platform/regression | Linux + Windows relevant tests, clean code discovery, deterministic replay, crash/restart behavior and release fingerprint pass |

### 10.3 Documentation, implementation and ownership rules

- **This Protocol is the sole V3 strategy runtime authority.** Research certification remains owned by Mei-Quant-LAB; the LAB handoff reference document provides package detail and must be harmonized, not silently overwrite Owner trading-mode decisions.
- Nothing here authorizes deleting directories, committing, deploying, enabling strategies or sending broker orders. Those are **implementation/deployment actions**, separate from approving the architecture document.
- Implementation must explicitly report what is already supported, what was changed, and which gates were actually tested. Mark unimplemented V3 interfaces as **TARGET V3**, never working software.
- Do not introduce gratuitous adapters, approval workflows or extra daemon services. Prefer the existing runtime and lowest-complexity implementation consistent with correct order handling.

**Final Owner contract:**

```text
One reviewed, independently qualified Strategy Package (one instrument/decision TF)
    -> verified release pin -> same V3 Registry
    -> Config creates scoped instances with immutable origin and approved inputs
    -> History + Indicators + pure evaluator generate Candidate
    -> SHADOW = simulated trades (zero order_send)
       TRADE  = strategy-approved trades (execution integrity -> MT5 order_send)
    -> One UI toggle, no second approval
```

## Package authority — unified model (2026-12-01)

[Package Authority Policy](STRATEGY_CERTIFICATE_POLICY.md) supersedes the separate certificate/expiry/Telegram mechanism. Reviewed pin and exact scope apply to all packages; neither grants TRADE by itself. Existing-position protection and reconciliation are independent of ENTRY authority.
