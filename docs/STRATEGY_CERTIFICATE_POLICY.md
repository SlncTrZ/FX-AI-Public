# Strategy Package Authority Policy — Unified Plug-and-Play (2026-12-01)

Status: approved unified package model (Owner directive 2026-12-01); local implementation verified. NOT production live activation.

## Authority and lifecycle

- **Single package standard (supersedes Built-in vs Private and external certificate JSON):** every runnable strategy lives under `deploy/strategies/<INSTRUMENT>/<TF>_<Name>/`, is reviewed and SHA-256 pinned in `deploy/strategy-package-pins.json`, and binds exact `strategy_id`, `version`, canonical single `instrument`, and `decision_timeframe`. There is no `_BUILTIN_ORIGINS`, `_ADOPTED_BUILTINS`, `private_plugin` redaction, or separate `strategy-certificates.json` / expiry alert outbox.
- Unpinned, tampered, or multi-symbol packages fail closed before entry (`PACKAGE_PIN_REQUIRED` / `CERTIFICATE_BINDING_MISMATCH`).
- New and bundled instances default to `run_mode: shadow`. Explicit Owner selection of `trade` on the Dashboard UI/API enforces CAS (`revision` + `instance_fingerprint`), single canonical symbol scope, and worker ACK (`WORKER_ACK_MISMATCH_ROLLED_BACK` on failure).
- ENTRY and protection follow [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection). Existing positions and protective/reconciliation paths never consult the entry gate.

## Independent certificate catalog

Retired as of 2026-12-01: `strategy-certificates.json` and `scripts/issue_strategy_certificate.py` are retired in favor of the single reviewed `deploy/strategy-package-pins.json` allowlist managed via `scripts/manage_packages.py`.

## Runtime and notification

`src/forex_ai/strategy/certificates.py` validates unified pinned-package identity and symbol scope for admission, candidate selection, Owner controls, rollback safety, and final dispatch preflight. Telegram certificate expiry sweeps are retired (`deliver_expiry_alerts` is a no-op).

## Acceptance / deployment gates

Local tests verify: unified pin enforcement across all packages, fail-closed rejection on missing/mismatched `package_fingerprint` or parameter/symbol drift, Owner `shadow -> trade` promotion requiring CAS + worker ACK, rollback safety, and lifecycle management via `scripts/manage_packages.py`.
