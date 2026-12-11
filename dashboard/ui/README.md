# FX-AI Command Center UI

**Classification:** Frontend Development & Release Guide.
**Canonical Authorities:** [Strategy Controls](../../docs/STRATEGY_CONTROLS.md) · [Strategy Authority](../../docs/STRATEGY_AUTHORITY.md).

The FX-AI Command Center is a React + TypeScript + Vite web application projecting journal, broker telemetry, and authenticated Owner controls. The UI is a presentation and command surface—it is never an independent broker or risk authority.

---

## Development & Verification Commands

Run inside an isolated development workspace (`Node 22+`):

```bash
cd dashboard/ui
npm ci
npm run build
npm test
npm run test:e2e
```

- `npm run test:e2e` runs browser acceptance against loopback fixtures using an approved Chromium binary (`CHROMIUM_BIN` when specified) without broker credentials.
- TypeScript checks alone do not substitute for `npm run build`, unit tests, or browser E2E acceptance.

---

## Build Integrity & Release Identity

- Production builds must be stamped with `FOREX_AI_RELEASE_ID=<tag>:<full-git-sha>` (generating `dist/build-integrity.json` via `scripts/stamp-build.mjs`).
- At runtime, backend `/api/release`, served frontend assets, and browser `X-Forex-AI-Release` headers must match. Mismatched or untagged builds are rejected by the backend on `ARM` and versioned writes (`RELEASE_IDENTITY_UNTAGGED`).
- `public/assets/configUI.json` is the source configuration; deployed releases serve their own immutable asset copy.

---

## UI Truth & Control Semantics

- **Owner vs Viewer:** Viewer sessions are strictly read-only and never receive private credentials or preset internals.
- **5-State Instance Truth:** `src/instance-truth.ts` separates `desiredMode`, `savedMode`, `appliedMode`, `effectiveMode`, and `readinessState`, isolating BTCUSD vs XAUUSD assets and canonical vs broker symbol names.
- **Mode & Profile Writes:** `StrategyControls.tsx` enforces `verify_ack: true` (HTTP opt-out is denied). `SAVED_PREVIEW`, `CONFIG_ACKNOWLEDGED`, and `UNAVAILABLE` are displayed distinctly; config ACK never implies financial fingerprint ACK.
- **Safety UX:** Boolean settings toggles auto-save immediately; `DISARM`-required actions (`MT5 Login`, `SWITCH ACCOUNT`) surface a `"Yêu cầu DISARM"` modal when `ARMED`; secret inputs mask saved values as `••••••••••••••••`; and `06 / LOGS` renders compact 1-line clickable rows with parsed reason/detail payloads.

See [Operator Manual](../../docs/OPERATOR_USER_MANUAL.md), [Architecture](../../docs/ARCHITECTURE.md), and [Deployment Guide](../../docs/DEPLOYMENT_GUIDE.md).
