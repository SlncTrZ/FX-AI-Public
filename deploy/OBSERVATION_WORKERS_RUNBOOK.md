# Observation & Background Workers Runbook

**Classification:** Systemd Daemon & Timer Operations Guide.
**Canonical Authorities:** [Runtime Policy](../docs/RUNTIME_POLICY_CONTRACT.md) · [Strategy Controls](../docs/STRATEGY_CONTROLS.md).

---

## 1. Unit Categories (`deploy/`)

Unit files in `deploy/` define the managed Linux `systemd --user` topology:

| Category | Examples | Behavior & Side Effects |
|---|---|---|
| **Continuous services** | `forex-ai-observe`, `forex-ai-macro-pass1`, `forex-ai-missed-quotes`, `forex-ai-d3-observation`, `forex-ai-research-watch`, `forex-ai-dashboard`, `forex-ai-owner-gateway`, `forex-ai-lan-gateway` | The base `.service` files use `Type=simple`. |
| **Timer-driven jobs** | `forex-ai-candidate-scan.timer`, `forex-ai-economic-calendar.timer`, `forex-ai-market-intelligence.timer`, `forex-ai-h1-vision-5min.timer`, `forex-ai-signal-wall.timer`, `forex-ai-signal-wall-research.timer`, `forex-ai-experience-research.timer`, `forex-ai-scan-archive.timer`, `forex-ai-ops-health.timer`, `forex-ai-execution-reconcile.timer`, `forex-ai-candle-export.timer`, `forex-ai-db-backup.timer`, `forex-ai-daily-audit.timer` | Each timer triggers a oneshot service. Check `systemctl --user list-timers --all 'forex-ai-*'` for the installed schedule. |
| **Pending review** | `forex-ai-review-pending.timer` | The timer and oneshot service ship in `deploy/`; the installer does not enable the timer by default. |
| **Steward observation** | `forex-ai-steward-agent.timer` → `forex-ai-steward-agent.service` | Enabled on fresh install; every four hours (`00,04,08,12,16,20:15 UTC`). `FOREX_AI_STEWARD_MODE` defaults to `SHADOW_ONLY`. Check systemd directly; the timer is outside the Service Health allowlist. |
| **Execution and auto-arm timers** | `forex-ai-execute-pending.timer`, `forex-ai-weekend-close.timer`, `forex-ai-auto-live-week.timer` | Trigger oneshot services; disabled and stopped on fresh install. |
| **Opt-in Protective Watchdog** | `forex-ai-manual-watchdog.service` | Disabled by default on fresh install; when enabled by Owner, attempts missing SL/TP after grace, reconciles uncertain modifications and falls back to the existing close path if protection fails. New entries stay blocked until flat/protected. |

> **Caution:** Observation journal writers (`run_observation_worker.py`, `run_missed_quote_worker.py`, `run_observe.py`) are not inert read-only inspectors—they maintain SQLite state, queue cursors, and cashflow-adjusted HWM checkpoints. Never launch `execute-pending` or `reconcile` merely as an observation check.

---

## 2. Operational Discipline

- **Calendar:** `FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` / `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES` default to 5 minutes each. Missing or unverified snapshot coverage blocks entries; verified coverage with no events in the window does not. Verify the feed if an expected blackout is absent.
- **Candle export:** In `candles_latest.json`, check for 50 closed bars per symbol on each of M1/M5/M15/M30/H1/H4. Measure a rollover/weekend gap from the previous close to the next open; distinguish scheduled closure from missing in-session bars.

- **Single-Writer Generation:** Before modifying or upgrading a worker, verify active units/timers (`systemctl --user list-units 'forex-ai-*'`) and avoid overlapping old and new release generations.
- **Account Checkpoints & Heartbeats:** `run_observe.py` writes account-scoped HWM checkpoints after reconciled history coverage and emits `runtime_heartbeats` (`HEALTHY`, `SYNCING`, `CONNECTING`, `DEGRADED`, `BLOCKED`). A `HEALTHY` heartbeat confirms sync freshness, not full historical deal coverage or financial ACK.
- **Rollback Safety:** On rollback (`deploy_local.sh rollback`), preserve newer journal facts and control states—never delete journal rows or reset safety controls to force green health.

See [Deployment Guide](../docs/DEPLOYMENT_GUIDE.md), [Operator Manual](../docs/OPERATOR_USER_MANUAL.md), [AI Decision Advisory](../docs/OLLAMA_AI_SAFETY_GATE.md), and [MT5 Account Runtime](../docs/MT5_ACCOUNT_DRIVEN_RUNTIME.md).
