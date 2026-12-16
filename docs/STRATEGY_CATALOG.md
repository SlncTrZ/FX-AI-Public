# Strategy inventory — derived source navigation

Classification: DERIVED GUIDE. No manually maintained runtime inventory or qualification list.

| Fact | Authoritative source |
|---|---|
| Reviewed package allowlist (`INSTRUMENT/TF_Name` → manifest SHA-256) | [release pin index](../deploy/strategy-package-pins.json) |
| Registered packages, versions and verified bytes | [package registry](../src/forex_ai/strategy/v3/registry.py) and each exact `manifest.yaml` |
| Package evaluator, typed parameters and original preset | `deploy/strategies/<INSTRUMENT>/<TF_Name>/` (`strategy.py`, `parameters.py`, `config.yaml`) |
| Schema-4 instance ids, modes, scope and parameters | [strategy.yaml](../config/strategy.yaml) (template, not applied config) |
| Effective instance state | Applied worker revision, Owner API, Journal and account/broker readback |
| Package rules | [Strategy Protocol](STRATEGY_PROTOCOL.md#02-strategy-package-lifecycle-policy--owner-approved-direction-2026-11-25) |
| Package ENTRY authority | [Reviewed pin and exact scope](STRATEGY_CERTIFICATE_POLICY.md) |

The template config carries scoped instances, including selected LAB ports. Other reviewed packages can be present in the pin index without an instance. Derive counts from these files, not this guide. An instance ID is not a package pin. Resolve the instance's strategy type and reviewed package identity before looking up its manifest; multiple instances may share one type.

Do not infer symbol/TF from a display label or broad market universe. No automatic qualification from research history. A package folder that is not in the pin index is inert: the registry never scans the source tree or a dropped directory. Bundled and last-good source templates currently default to `run_mode: shadow`. An existing applied Owner selection is a separate runtime fact; neither template nor pin proves deployment, broker acceptance or profitability. Historical inventory/research comparison is evidence, not a competing current catalog; consult the dated audit through the authorized local workspace.

Source topology: `src/forex_ai/strategy/` holds only shared libraries (contracts, base, scope, session, history planner, indicators access, LAB semantics/presets, package manifest/release/loader). Every strategy is scoped and registered by its own package. A package may reuse pure evaluator helpers from the shared library when those files are included in its reviewed dependency pins.

Read [configuration guide](../config/STRATEGY_CONFIG.md) and [Owner controls](STRATEGY_CONTROLS.md) for use. Dynamic catalog and lifecycle decisions follow the protocol; no manual duplicate parameter tables.

## Decision-clock scope

The Full and Public distributions contain M5/M15 decision packages only.
Higher-timeframe candles and indicators remain available as context. The
previous M30/H1 packages are not installed, pinned or configured by either
new distribution. Release history remains available in predecessor artifacts
and Git; do not copy former packages into the new installation.

Existing installations with the removed pins cannot take the ordinary
preserve-and-add-only update. Use a separately accepted archive migration
only after positive broker and journal drain and both worker acknowledgments
under the predecessor. Keep existing protection and reconciliation active until
then. Fresh installation passing does not establish upgrade or rollback support.
