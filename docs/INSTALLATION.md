# Cài đặt FX-AI

Classification: CANONICAL INSTALLATION PROCEDURE. Linux production, Windows sandbox; [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) owns control and dependency boundaries. Use a verified release/source tree, Python 3.12, Docker MT5 and systemd user. Node.js 22 is required if building UI locally; use the existing locked workflow.

After explicit installation approval, from the selected source root:

```bash
PYTHONPATH="$PWD/src" python3.12 scripts/first_install.py bootstrap \
  --source-root "$PWD" \
  --app-root "$HOME/apps/forex-ai" \
  --runtime-venv "$HOME/.venvs/forex-ai-runtime" \
  --release-layout
```

`--release-layout` installs the layout the updater and release cutover operate on. `--app-root` is the product runtime root: the release tree lands in `$HOME/apps/forex-ai/releases/<release-id>`, its managed venv in `$HOME/apps/forex-ai/venvs/<release-id>`, and `--runtime-venv` (`$HOME/.venvs/forex-ai-runtime`) is the stable venv alias. The Core/Owner/Monitor `current` aliases (`$HOME/apps/forex-ai/current`, `$HOME/apps/forex-ai-owner/current`, `$HOME/apps/forex-ai-monitor/current`) point at that release, so later releases use the [Update Runbook](UPDATE_RUNBOOK.md) rather than a second bootstrap. The edition channel `config/update-channel.json` is seeded from the installed artifact and recorded in the install receipt: a Public artifact stays token-free, a Private Full artifact keeps `requires_token: true`; an existing operator copy is never overwritten.

Omitting `--release-layout` keeps the direct/flat layout (one `--app-root` tree with the caller-supplied venv) for the Windows sandbox and development. `bootstrap` still creates the legacy external aliases (`$HOME/forex-ai/current`, `$HOME/forex-ai-owner/current`, `$HOME/forex-ai-monitor/current`) pointing at the flat tree, but there are no `releases/` or `venvs/` roots and the layout is not updater-compatible; `--app-root` must not overlap `--source-root`.

Verify the same paths using the installer's `verify` operation; use [first-run setup](FIRST_RUN_SETUP_V2.md) for Owner Console navigation and dated evidence. Bind and check intended account/server/currency via the Owner controls. Existing operator config must not be overwritten; no implicit ARM, DISARM, KILL, live activation or migration. Inspect actual scope, certificate, package and release gates first. For an existing installation use [Update Runbook](UPDATE_RUNBOOK.md), not a second bootstrap procedure.

## Installer operations

- **`stage`**: Inert staging of seed configs and the two allowlisted unit templates into a disposable directory. Requires an existing managed venv and `--disposable`; runs no pip, database, or systemd step. Writes `staging-receipt.json`.
- **`bootstrap`**: Full fresh install — provisions the isolated venv and hash-locked dependencies, installs the `fx-ai` package, lays out the app tree, seeds configs (including the empty `news.env` and the artifact's `update-channel.json`, never overwriting operator files), initializes the database (Schema v17), syncs the UI bundle, starts the MT5 container, checks the Telegram alert notifier, and enables the safe systemd user workers/timers (including the `forex-ai-macro-pass1` Pass 1 worker). Execution units stay disabled. With `--release-layout` it also creates the versioned release/venv roots and the Core/Owner/Monitor + venv aliases the updater switches. Exit codes: 0 `OPERATIONAL`, 2 `INSTALLED`, 3 `PARTIAL`.
- **`install`**: Idempotent layout, seed configs, UI sync, database initialization, and unit templates against an existing managed venv (it validates the venv; it does not create it or install dependencies — that is `bootstrap`). The layout (`release` under `releases/` or `flat`) and the seeded edition channel are recorded in `install-receipt.json`. `--app-root` must not overlap `--source-root`.
- **`verify`**: Post-install health audit (base state, safe controls, MT5 port, Telegram alert notifier, dashboard socket, UI-API probes). Exit 0 `VERIFIED`, else 2 `DEGRADED`.
- **`status`**: Inspects installed state, configuration completeness, and safety controls (`armed`, `kill_switch`, `mode`) from the journal.
- **`recover`**: Restores missing seed config files without overwriting operator data. It does not roll back releases; release rollback is the coordinated cutover path in [Update Runbook](UPDATE_RUNBOOK.md).

## Observation defaults

On Linux, bootstrap enables `forex-ai-steward-agent.timer`. It runs `forex-ai-steward-agent.service` every four hours (`00,04,08,12,16,20:15 UTC`); `FOREX_AI_STEWARD_MODE` defaults to `SHADOW_ONLY`. `RANKING_ACTIVE` opts into candidate selection. The calendar gate uses a window configured by `FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES` and `FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES` (5 minutes each by default).

Check the [operator manual](OPERATOR_USER_MANUAL.md) for the `candles_latest.json` 50-bar, six-timeframe snapshot and session-gap checks.

## News ingest configuration

Fresh install seeds `$HOME/.config/forex-ai/news.env`, mode `600`, with an
empty `NEWS_INGEST_API_KEY` (the route stays closed). To enable ingest, after
explicit authorization:

1. Put one line `NEWS_INGEST_API_KEY=<random-32-bytes-hex>` (generated on the host) into that file; never commit, log or paste it.
2. The Owner gateway unit already loads the file via `EnvironmentFile=-%h/.config/forex-ai/news.env`. Without a value the route answers `503 NEWS_INGEST_UNAVAILABLE`; this is a fail-closed state, not an install failure.
3. Keep the `forex-ai-macro-pass1` worker enabled; it is the only consumer of the Pass 1 queue and runs without any news producer being online.
4. News ingest needs no Telethon session or phone/OTP/2FA prompt. The Telegram **alert notifier** keeps its existing Telethon setup (`telegram.env`, `scripts/setup_telethon.py`) and is independent of the news path.

The sender (`fx-news`) must be provisioned with the same key and must send exactly one `Host` matching `FOREX_AI_OWNER_ORIGIN`; `Origin` and cookies are not used on this route. Contract and error codes: [News ingest](NEWS_INGEST.md), ingress: [Owner tunnel](OWNER_TUNNEL.md).

## Schema4 initial configuration and migration boundary

Bundled and last-good source templates start scoped SHADOW. First installation must seed only missing files; existing Owner configuration and valid grants are not overwritten or silently reset. Verify reviewed catalog, bound account, worker revision ACK and separate financial provenance. Current account HWM checkpoint changes, financial profile/receipt and package migration need full locked installer/recovery acceptance before production activation. See [Strategy Protocol](STRATEGY_PROTOCOL.md), [Strategy Authority](STRATEGY_AUTHORITY.md), [Strategy Controls](STRATEGY_CONTROLS.md) and [Update Runbook](UPDATE_RUNBOOK.md).
