# First-Run Setup V2 — Core-first / Owner Console / Migration

Historical status (2026-11-18; not current runtime). The published `v0.2.9` release was
installed on the documented production host as a sealed release bundle (see
"Production host" below and the deployment receipt in [dated status](../STATUS.md));
`v0.2.4` was the previously installed release. v0.2.3 was published but
its separate Windows CI failed; v0.2.4
adds mandatory Windows regression before GitHub Release publication.
Any further rollout or activation is a separate Owner-approved operation.
Current source metadata is `v0.3.31`; see [version control](VERSION_CONTROL.md)
for release identity and [installation](INSTALLATION.md) for installer
capabilities (`quick-install` and runtime-venv MT5 readiness probe).

## Boundaries

- Broker login is NOT a prerequisite to running FX-AI Core and Owner Console.
  Core config, journal readiness, connected broker and TRADE authorization
  are distinct states.
- The CONFIG dialog provides FIRST RUN & SETTINGS. Access requires an
  authenticated Owner session; a Viewer cannot access the setup routes.
- Read-only `GET /api/owner/setup` returns allowlisted, non-secret settings
  with revision fingerprints, credential-presence booleans and actual journal
  ARM state (not an invented Trading Ready status).
- `POST /api/owner/settings` uses allowlisted fields, revision CAS and
  risk schema validation; requires a readable, DISARMED journal. Settings
  writes receive an owner-only backup and hash-only audit event, with
  rollback on audit failure. Does not modify ARM or strategy parameters.
- Editable fields currently include shared risk monitoring/technical
  broker fences, model name/decision budget, Telegram recipient IDs **and
  opt-in Level band policy** in `sizing-policy.json`. Level is configured
  in whole percentage points in Console (`0.1` = 0.1%, `0.05` = 0.05%);
  the exact Decimal fractions stored are `0.001` and `0.0005`. The API
  validates the entire policy, strictly ordered boundaries, one unbounded
  final band, revision CAS, and disarmed journal. No strategy is silently
  opted into Level or re-sized while a position is open.
  The existing notification loader consumes app.yaml.notifications.
  No password, API key/hash, OTP or session contents is accepted, logged
  or returned by these routes.
- `GET /api/owner/mt5-preview` reads identity/equity from an already
  authenticated MT5 session. `POST /api/owner/mt5-bind` verifies the same
  fingerprint under a local binding lock, requires DISARM, and uses the
  existing first-snapshot audited V0 path. An existing V0 is not re-anchored
  on login/restart; a different account binding is blocked. No login
  credentials transit the Owner HTTP API.
- The Owner setup UI uses readable field labels (for example,
  `Max Risk/Trade (%)`, `Max Open Risk (%)` and `Max Active Orders`),
  number inputs with units, and helper descriptions. Wire keys, CAS revisions
  and server-side validation remain unchanged. Binding uses an accessible
  confirmation dialog showing the MT5 account identity/equity; Cancel or Escape
  sends no bind request. The Confirm button alone submits the existing
  `confirmation: "BIND ACCOUNT"` API value together with the previewed
  fingerprint. This is a presentation change, not a weaker backend account
  identity check. As of 2026-11-18 this UX update is tested in source but
  is not yet installed into the running local-hotfix bundle.
- Trading authorization is separate: no setup operation toggles ARM, TRADE
  or sends broker orders.
- Demo and live are separate installations: separate operator home,
  configuration directory, journal, MT5/Wine volume and unit set. A host
  verified against a demo account is not live evidence, and live activation
  needs separate Owner authorization, a fresh binding and flat inventory.
- The Console reuses the existing `GET /api/status` endpoint to show
  read-only service status. An unavailable service or broker does not
  trigger an automatic restart or change the ARM state.
- News ingest is a machine-to-machine webhook, not an interactive login. The
  Console only shows whether `NEWS_INGEST_API_KEY` is present in the gateway
  environment; the key is provisioned in `$HOME/.config/forex-ai/news.env`
  (mode `600`) and never entered, logged or returned through a browser route.
  Rotating it is a gateway restart, not a Console action. The news producer no
  longer uses Telethon, OTP or a hosted session; the separate Telegram **alert**
  notifier keeps its existing `scripts/setup_telethon.py` flow and is unrelated
  to news ingest.

## CLI prototypes (from a verified, unpacked release tree only)

Read-only migration inventory:

```bash
python -B scripts/first_run.py plan-migration --home <operator-home>
```

Clean Core-first host install:

```bash
python -B scripts/first_run.py install --source-root <verified-release-root> --app-root <empty-app-path> --runtime-venv <new-venv-path>
```

The clean installer reuses the existing bootstrap, with MT5 provisioning
postponed. It refuses an occupied app root, an existing
runtime venv, any existing operator account binding/configuration or
journal, and overlapping source/app/venv paths. Its default venv is
outside the app tree at `~/.venvs/forex-ai-core`. For a fresh operator
home, the command can omit optional flags from within an already verified
unpacked release: `python3 -B scripts/first_run.py install`.
This is **one command after obtaining a trusted release**, not yet a
single-command online download/verification/install flow. The user must
still configure Owner credentials and verify service readiness. Starting in
`v0.3.20`, `first_install.py quick-install` (archive + checksum + tag + SHA)
automates verified archive installation, while still requiring the archive to
be obtained separately; see [installation](INSTALLATION.md).

## Production host: v0.2.4 SEALED BUNDLE INSTALLED (2026-11-18)

Read-only inventory on 2026-11-17 found the prior state: installed v0.2.1 in a
legacy flat layout, missing atomic current aliases, the Python package installed
editable from a CIFS mount of a developer workstation, a stale release manifest
and a stale `release-previous.json`; external config/database, account binding
and audited V0 were present.

On 2026-11-18 the operator authorized installing the published `v0.2.4`
artifact (`fx-ai-v0.2.4-c288cbe4d8b6.tar.gz`, SHA-256
`34095fc2043a041523c6176ed59bbad1761018e3dcd7e9f60f88dce980bfc19e`). The host
now has the bundle layout: release `v0.2.4:c288cbe4d8b62599ec3683d9a657d5f72f83dc04`
under `~/apps/forex-ai/releases/`, a managed venv under `~/apps/forex-ai/venvs/`
aliased as `~/.venvs/forex-ai-runtime`, and Core/Owner/Monitor `current`
aliases pointing at that release. `scripts/update_policy.py` reports
`ALREADY_CURRENT`, so later releases go through `scripts/deploy_local.sh update`.

The replaced legacy tree was not retained, so this install has no in-place
rollback copy. The journal was not recreated or migrated: schema 17 unchanged,
`armed=1`/`kill_switch=0` kept by the operator, no open positions and no
uncertain order intents. `ops_health` reported healthy with `db_integrity: ok`.
The optional five-minute H1-Vision worker still fails closed with
`VISION_NOT_CONFIGURED` because no vision model is configured; that predates
this deploy.

**Update 2026-11-18 (evening):** the production host now runs `v0.2.9` (`current` →
`releases/v0.2.9-20261118T103958Z-44334b78b557`, release identity
`v0.2.9:44334b78b557c402ebcf1ea7095708c0bf42f9c3`). The `v0.2.4` and `v0.2.7`
sealed bundles are retained, so a previous-bundle rollback path now exists;
the 'keeps none' note in "Future cutover requirements" below applied only
to the `v0.2.4` install.

## Future cutover requirements

Migration work is complete on this host. What remains for any further change is
the ordinary update boundary: an Owner-approved maintenance window, database
and account/V0 verification, and a proven rollback path (the current install
keeps none, so a future release must be verified before the switch).

## OPEN product work (do not mislabel as completed)

- Launch an authenticated MT5 terminal login UI (protected Docker/Wine
  noVNC or native Windows launcher) without handling credentials in Console.
- Owner-side key status for news ingest (present/absent) and restart-based
  rotation; validated hot reload of `NEWS_INGEST_API_KEY` is not implemented.
- Complete all remaining Settings classes and per-service validated reload.
  Level band editing itself is implemented and tested, but does not
  hot-reload already-running strategy engines.
- Verified signed one-command bootstrap for supported platforms, plus
  Windows Service and direct-Wine acceptance. Never pipe unverified
  network scripts into a shell.
- Isolated fresh Linux/Windows install E2E, full CI, independent
  release signing and production migration rollback tests.

Offline smoke: `tests/test_first_run_setup_v2.py`,
`tests/test_news_ingest.py`,
`tests/test_owner_gateway.py`,
`dashboard/ui/tests/setup-console-render.test.mjs`.
The `v0.2.9` release is installed on the production host as recorded above. Future
production deployments remain separately gated, and no rollout authorizes ARM
or broker orders.

Canonical references: [INSTALLATION](INSTALLATION.md).
