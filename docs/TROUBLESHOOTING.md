# FX-AI Troubleshooting & Incident Diagnostics

**Classification:** Incident Diagnostic Runbook.
**Canonical Authorities:** [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) · [Update Runbook](UPDATE_RUNBOOK.md) · [Strategy Authority](STRATEGY_AUTHORITY.md) · [Strategy Controls](STRATEGY_CONTROLS.md) · [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md).

Diagnose issues by layer and preserve journal/broker evidence. Never delete journal rows, bypass risk gates, or clear `KILL` before confirming root cause.

---

## Quick Triage Matrix

| Symptom | Primary Layer | First Command / Check |
|---|---|---|
| `SYSTEM DEGRADED` banner | Observer / Resilience | Inspect `runtime_heartbeats` (`reason`) & `journalctl --user -u forex-ai-ops-health.service -n 20` |
| `ARM` rejected (`HTTP 409`) | Controls / Release / MT5 | Read sanitized `reason` & `/api/release` vs `X-Forex-AI-Release` |
| No live entries despite signal | Strategy / Risk / Execution | Check mode (`TRADE` vs `SHADOW`), `Entry Execution`, `ARM`, account binding, fresh risk |
| `MACRO_EVENT_BLACKOUT` | Calendar / new entry | Compare event UTC with scan or `fresh_revalidate` time and `FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` / `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES` (5 minutes each by default). Open **05 / Economic Calendar** for the window, or **09 / System Diagnostics** for status. |
| `ECONOMIC_CALENDAR_*` | Calendar unavailable / new entry | Check the timer, service log and `GET /api/economic-calendar`. A missing, invalid or stale snapshot is not an empty covered schedule. On upgrade, install the revised calendar units and verify a fresh snapshot before relying on the new entry gate. |
| `STEWARD_*` | Selection | Compare `STEWARD_ADVISORY_DECISION` effective mode and snapshot age (6h TTL) with `STEWARD_INTERVENTION` and `STEWARD_SHADOW_DEMOTION`. `FOREX_AI_STEWARD_MODE=SHADOW_ONLY` is the default. Check `forex-ai-steward-agent.timer` and the journal for `forex-ai-steward-agent.service` (every four hours, `00,04,08,12,16,20:15 UTC`). |
| `COUNTERFACTUAL_PENALTY_AUTO_FALLBACK` | Steward feedback | Inspect `counterfactuals_v1` and the decision snapshot: a missed winner scores -2x its return; fallback makes ranking advisory again. |
| `candles_latest.json` incomplete | Candle exporter / session | Check status per symbol and timeframe: 50 closed bars on each of M1/M5/M15/M30/H1/H4. For rollover/weekend gaps compare the previous close to the next open; do not dismiss missing in-session bars. |
| `202` on news, no Pass 1 verdict | `forex-ai-macro-pass1` | Check `forex-ai-macro-pass1` status, `macro_pass1_pending_v2`, `macro_flows_v2` |
| Reconcile unit `exit 6` | Execution Lifecycle | Inspect `execution_fill_risk_v1` / `order_intents_v1` (`ACTUAL_FILL_RISK_EXCEEDS_APPROVAL`) |
| `MT5_READY` but no terminal/account | Installer / MT5 IPC | On `v0.3.19` and earlier the installer checks only port `127.0.0.1:18812`. Prove `initialize`/`version`/`terminal_info`/account before binding; see §6. |
| MT5 container restarts in a loop / `exit 1` | MT5 container / Wine | Inspect `scripts/mt5_container.sh logs`; upstream image is not restart-safe and the pinned entrypoint fixes stale FIFO plus the non-first-run `return`. Existing containers keep the old entrypoint until recreated — §6. |

---

## 1. `SYSTEM DEGRADED` & Market Sync Faults

Inspect `runtime_heartbeats` (`health_state`, `reason`) in `$HOME/.local/share/forex-ai/forex.db` (read-only `mode=ro`) and `journalctl --user -u forex-ai-ops-health.service`.

- **`GAPPED_BARS:<symbol>:<tf>:<left>-><right>`:** Missing closed bars are fail-closed.
  - Built-in exemptions cover daily rollover breaks (`20:00–23:59 UTC`, `<= 2h`), FX weekend closures, and Exness-style Sunday morning crypto maintenance (`07:00–08:59 UTC`, `<= 30m`).
  - Any other genuine broker maintenance outage requires an explicit, Owner-reviewed entry in `$HOME/.config/forex-ai/market-closures.yaml` (validated via `forex_ai.runtime.market_closures.load_closures()`). Inspect `GAP_ACCEPTED_CLOSURE` audit events for verification. Never fabricate bars.
- **`STALE_TICK:<symbol>` / `TICK_UNAVAILABLE:<symbol>`:**
  - Non-crypto symbols (FX/Metals) during weekend closure (`Fri 17:00 NY -> Sun 17:05 NY`) are treated as `WEEKEND_CLOSED:<symbol>` without degrading system health while preserving `contracts_fingerprint`.
  - Stale ticks during open market hours or on 24/7 crypto symbols (`BTCUSDm`) remain fail-closed `DEGRADED`. Check MT5 terminal connectivity, RPyC bridge (`127.0.0.1:18812`), and broker market watch subscription.
- **`EXTERNAL_POSITION_UNPROTECTED`:** A manual or external position lacks SL/TP. New entries stay blocked until protected or closed. When enabled by Owner, `forex-ai-manual-watchdog.service` first tries to attach the missing SL/TP after the 100 ms grace; if it cannot protect the position, it uses the existing close fallback after rechecking, reconciling ambiguous sends before retry with no double dispatch. See [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#protected-manual-position-sl-policy-owner-approval-2026-11-21-f10-manual-only-revision-2026-12-17).

---

## 2. `ARM` Rejected (`HTTP 409`)

Inspect the exact JSON `reason` and `/api/release`:

- **`RELEASE_MISMATCH_RELOAD_REQUIRED` / `RELEASE_IDENTITY_UNTAGGED`:** Hard-reload the browser UI or verify backend/UI release parity (`FOREX_AI_RELEASE_ID`).
- **`MANUAL_SAFETY_LOCK_ACTIVE`:** `kill_switch=1` is active. If `reason=INSTALLER_SAFE_DEFAULT` on a fresh DB, clear only via:
  ```bash
  python scripts/reset_installer_safety_lock.py --confirm RESET-INSTALLER-SAFETY-LOCK
  ```
  Manually engaged `KILL` requires explicit Owner `UNKILL` (`CLEAR KILL`).
- **`EXECUTION_DISABLED`:** Toggle via Owner **Entry Execution** switch (`/api/owner/execution-switch`); requires `DISARMED`.
- **`PREFLIGHT:<reasons>` / MT5 errors:** Verify `Algo Trading` is enabled on MT5 (`terminal_info().trade_allowed`), account is bound, and no unprotected positions exist.
- **`STRATEGY_REVISION_CONFLICT`:** Belongs to strategy config CAS, not `ARM`. Reload current strategy revision and retry.

---

## 3. No Entry or Stale Telemetry

Check each gate independently—none implies the others:

1. Strategy instance `effectiveMode` is `TRADE` (not `SHADOW`) and `readinessState` is ready.
2. `armed=1`, `kill_switch=0`, and `Entry Execution` is enabled.
3. Account is bound, symbol mapping is resolved (`account-symbol-map.json`), and MT5 `Algo Trading` is `ON`.
4. Package pin matches `deploy/strategy-package-pins.json`, catalyst/signal is not expired, and fresh risk fits within Operating Profile caps.
5. Decision AI (`ADVISORY_ONLY`) `BLOCK` or `UNAVAILABLE` is audited diagnostically in `src/forex_ai/integration/execution.py` and does not replace deterministic risk gates.

---

## 4. News Ingest & Macro Pass 1

Contract and error codes: [News Ingest](NEWS_INGEST.md). Diagnose by HTTP/journal layer:

- **`403 OWNER_HOST_OR_SOURCE_DENIED`:** Verify exact `Host` header matches `FOREX_AI_OWNER_ORIGIN` and sender IP is in the gateway allowlist.
- **`503 NEWS_INGEST_UNAVAILABLE`:** `NEWS_INGEST_API_KEY` missing from `forex-ai-owner-gateway` environment (`news.env`).
- **`401 NEWS_INGEST_UNAUTHORIZED`:** Key mismatch between `fx-news` and `news.env` after key rotation.
- **`409 NEWS_INGEST_CONFLICT`:** Duplicate `(source_id, external_id)` with altered `title`/`text`. Reconcile upstream; do not delete DB rows.
- **`202` with no Pass 1 verdict:** First check `news_id`: `RESEARCH_ONLY` intentionally has no job, and `DUPLICATE` does not requeue. For an ordinary item check `systemctl --user status forex-ai-macro-pass1`, then inspect `macro_pass1_pending_v2` (`attempts`, `retry_at_utc`, `expires_at_utc`) and `macro_flows_v2.pass1_reason`. The worker checks every 2 seconds but retries a pending item at 2-minute intervals. A maximum of 3 attempts or 2 hours applies, not an ENTRY bypass.
- **`413` / `415` / `400`:** Sender payload defect (> 250 KB, non-JSON, missing timezone, extra fields).

---

## 5. Uncertain Order Dispatch & Reconcile Failures

- Preserve `SEND_STARTED` / `UNKNOWN` intents; reconcile against actual broker orders, deals, and positions. Never blind-resend or delete rows.
- **`ACTUAL_FILL_RISK_EXCEEDS_APPROVAL` (`forex-ai-execution-reconcile.service` exit `6`):** Actual broker fill slippage/risk exceeded approved limit on an intent. Inspect `execution_fill_risk_v1` and `order_intents_v1` to resolve the blocker under Owner supervision. See [Deployment Guide](DEPLOYMENT_GUIDE.md#recover-or-roll-back-the-whole-bundle).

---

## 6. Installer, Update & Environment Failures

Follow [CI/CD](CI_CD.md) and [Update Runbook](UPDATE_RUNBOOK.md):

- **Update hard stops:** `UPDATE_RECOVERY_REQUIRED`, `UPDATE_COMPONENTS_OUT_OF_SYNC`, `UPDATE_ACTIVE_RELEASE_UNVERIFIED`, `UPDATE_IMMUTABLE_TAG_CONFLICT`, and `UPDATE_DOWNGRADE_REFUSED` halt upgrades safely—never reinstall over live data to bypass them.
- **`ModuleNotFoundError` (`pandas`, `rpyc`, etc.):** System Python lacks project dependencies. Always use the managed runtime venv (`~/.venvs/forex-ai-runtime/bin/python`) or an isolated hash-locked venv (`pip install --require-hashes -r requirements.lock`).
- **`bootstrap` exit `2` (`INSTALLED`) / `3` (`PARTIAL`):** Read `component_states` / `failed_components` in JSON output; fix the named component and rerun.
- **`verify` reports `DEGRADED`:** Inspect `layers` (`base`, `safe_controls`, `mt5`, `telethon`, `dashboard`, `api`). Closed MT5 RPyC (`127.0.0.1:18812`) or missing dashboard socket triggers `DEGRADED`. Missing optional `telethon` alert session is `SKIPPED` unless probe fails.
- **False MT5 ready (`v0.3.19` and earlier):** `bootstrap`/`verify` check only that `127.0.0.1:18812` accepts TCP, so `MT5_READY`, `INSTALLED` or `OPERATIONAL` can coexist with a terminal that cannot `initialize()`. Those releases have no `MT5_IPC_UNAVAILABLE`/`MT5_ACCOUNT_LOGIN_PENDING` outcome. Do not bind, enable execution or ARM from the installer verdict; prove terminal IPC and account identity in the operator context first.
- **MT5 container restart loop, `terminal64.exe` leak, or exit `1`:** The upstream `lprett/mt5linux` image is not restart-safe (stale server FIFO; config step returns `1` on non-first runs under `set -e`), and a mismatched Wine/MT5 build can spawn duplicate `terminal64.exe` processes on repeated `initialize()` retries. `scripts/mt5_container_entrypoint.sh` guards and patches both before `main.sh`, and `scripts/mt5_container.sh` applies default `--memory 2g` and `--pids-limit 256` bounds (`FOREX_AI_MT5_MEMORY_LIMIT` / `FOREX_AI_MT5_PIDS_LIMIT`) so a runaway container cannot OOM-kill the host. Because `start`/`restart` reuse an existing container, run `scripts/mt5_container.sh recreate` inside an authorized maintenance window to replace only the container while keeping the Wine volume, and run `scripts/mt5_container.sh doctor` to inspect image, entrypoint mode, container `wine --version` and `terminal64_procs` count (>1 indicates a Wine/MT5 IPC spawn leak). For Wine 10/11 or non-`mt5linux` images, verify `FOREX_AI_MT5_ENTRYPOINT_MODE` (`auto` or `image-default`) and tune `MT5_RPYC_TIMEOUT_SECONDS` / `MT5_INIT_TIMEOUT_MS` if `initialize()` hits `-10005` timeout. A visible terminal window, a downloaded build or an open port is not IPC evidence.
- **`DOCKER_DAEMON_UNREACHABLE` or `VENV_CREATION_FAILED` on Ubuntu:** Ensure the service user can reach the Docker daemon (`docker` group or rootless `DOCKER_HOST`), install `python3.12-venv` on Ubuntu/Debian before running `bootstrap`/`quick-install`, and enable `loginctl enable-linger <user>` for non-interactive `systemctl --user` sessions.
- **Demo versus live:** do not rebind a demo-verified host to a live account to "finish" acceptance. Demo and live need separate homes, journals, Wine volumes and bindings, and live activation needs separate Owner authorization plus flat/drained evidence. The scheduled updater lane is demo-only; it never changes the saved ARM/DISARM/KILL state.
- **Missing UI (`index.html`) or `Build UI with FOREX_AI_RELEASE_ID`:** Build stamped UI (`cd dashboard/ui && npm ci && FOREX_AI_RELEASE_ID=<tag>:<sha> npm run build`) or extract `dashboard/ui/dist` from the CI release tarball before running `deploy_local.sh update`.
- **Windows sandbox note:** `requirements-windows-sandbox.lock` pins `mt5linux`; dashboard listens on `127.0.0.1:18765` instead of a Unix socket.

---

## 7. Capital Profile, Reservation & HWM Error Codes

| Reason / State | Inspection & Safe Action |
|---|---|
| `CAPITAL_POLICY_CHANGED` / `CAPITAL_RISK_DECISION_CHANGED` | Compare frozen approval vs current effective policy. Re-evaluate known-unsent entry; never resize/replay. |
| `FRESH_VOLUME_CHANGED` | Fresh sizing differs from approved lot. Verify current contract pricing and original approval. |
| `CAPACITY_EVIDENCE_STALE` / `CAPACITY_ACCOUNT_MISMATCH` | Verify capture age, account binding, and symbol mapping; re-observe in bound context. |
| `MARGIN_RESERVE_LIMIT` | Free margin after the proposed order and outstanding margin reservations would fall below the reserve. Check broker and ledger exposure; never force release. Account total and correlated risk amounts are display references only. |
| `HWM_ACCOUNT_HISTORY_INCOMPLETE` / `HWM_CHECKPOINT_MIGRATION_REQUIRED` | Missing contiguous same-account ledger or checkpoint fields; do not reset HWM or assume zero drawdown. |
| `PACKAGE_RUN_MODE_INVALID` | Schema 4 persists only `shadow` or `trade` (`observe` is legacy display only). |
| `DERISK_LOSS_STREAK_UNAVAILABLE` | Missing instance-attributable closed-position evidence; do not fabricate zero. |
| `WORKER_ACK_REQUIRED` / `WORKER_ACK_MISMATCH_ROLLED_BACK` | `WORKER_ACK_REQUIRED` rejects an opt-out before writing. On rollback, verify the restored revision and audit. A wake notification or refresh alone is not proof of application. |
| `MACRO_SOURCE_UNAVAILABLE_EXPIRED_OR_CHANGED` | Check the original publication time, unique approval receipt and confidence provenance against the current flow. Do not re-age news or disturb open position SL/TP. |
| Candle export `UNAVAILABLE` / `DEGRADED` | Inspect `<data_dir>/runtime/candles_latest.json` per-symbol status and exporter timer. |

Follow [Strategy Authority](STRATEGY_AUTHORITY.md), [Strategy Controls](STRATEGY_CONTROLS.md), and [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md).
