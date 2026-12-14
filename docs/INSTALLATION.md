# Cài đặt FX-AI

Classification: CANONICAL INSTALLATION PROCEDURE. Linux production, Windows sandbox; [Runtime Policy](RUNTIME_POLICY_CONTRACT.md) owns control and dependency boundaries. Use a verified release/source tree, Python 3.12, Docker MT5 and systemd user. Node.js 22 is required if building UI locally; use the existing locked workflow.

## Quick install from GitHub Releases

Use an unprivileged Linux service account with Python 3.12 (`python3.12-venv` included — native on Ubuntu 24.04; install Python 3.12 + `python3.12-venv` on Ubuntu 20.04/22.04/26.04), Docker access (docker group or rootless `DOCKER_HOST`), and a working systemd user session (`loginctl enable-linger <user>` for SSH/headless hosts). This is the same command for [Public](https://github.com/SlncTrZ/FX-AI-Public/releases) and [Private Full](https://github.com/SlncTrZ/FX-AI/releases). Download the release `.tar.gz` and its matching `.tar.gz.sha256`. Public downloads are anonymous; Private downloads require repository read access (for example, `gh auth login` followed by `gh release download --repo SlncTrZ/FX-AI <tag>`).

Use `scripts/first_install.py` from a trusted checkout of that release tag (no source build required). Obtain the full commit SHA independently from the annotated GitHub tag, for example `git rev-parse '<tag>^{commit}'` in that checkout. Then run:

```bash
python3.12 -B scripts/first_install.py quick-install \
  --archive "$ARCHIVE" --checksum "$ARCHIVE.sha256" --tag "$TAG" --sha "$TAG_COMMIT"
```

The command verifies the archive, file hashes, edition, wheel, stamped UI and pins, then uses the bundled wheel and UI without Node.js or an FX-AI source build. It seeds `~/.config/forex-ai`, stores the journal in `~/.local/share/forex-ai`, and installs the standard updater-compatible aliases below. It preserves existing operator config and refuses to run over an existing runtime/journal. For an installed system use the [Update Runbook](UPDATE_RUNBOOK.md). Private unattended updates use the separately configured release credential documented there. Exit `2` means `INSTALLED` with optional setup still pending; exit `3` means `PARTIAL` (see component results). Continue with [first-run setup](FIRST_RUN_SETUP_V2.md).

**Release availability.** `quick-install`, the runtime-venv MT5 readiness probe, and multi-Wine/OOM container guards are included starting in `v0.3.20`. On `v0.3.19` and earlier, use `bootstrap`/`verify`; their MT5 layer checks only that RPyC port `127.0.0.1:18812` is open, so `MT5_READY`, `INSTALLED` or `OPERATIONAL` there mean *port reachable*, not *terminal initialized or account observed*. Do not bind an account, enable execution or ARM from that status alone.

## Bootstrap from a source tree or custom paths

From the selected source root:

The release-layout CLI seals the release using the managed runtime interpreter; the host Python does not need Pydantic or the FX-AI package installed.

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
- **`quick-install`** (`v0.3.20+`): Verifies a published archive plus checksum, tag and SHA, then runs the same standard Linux bootstrap; refuses an existing runtime/journal and requires a Linux host. See [release availability](#quick-install-from-github-releases) above.
- **`install`**: Idempotent layout, seed configs, UI sync, database initialization, and unit templates against an existing managed venv (it validates the venv; it does not create it or install dependencies — that is `bootstrap`). The layout (`release` under `releases/` or `flat`) and the seeded edition channel are recorded in `install-receipt.json`. `--app-root` must not overlap `--source-root`.
- **`verify`**: Post-install health audit (base state, safe controls, MT5 terminal and account readiness, Telegram alert notifier, dashboard socket, UI-API probes). An explicit MT5 authorization rejection during initialization is `MT5_ACCOUNT_AUTH_FAILED` (bootstrap `PARTIAL`). Exit 0 `VERIFIED`, else 2 `DEGRADED`.
- **`status`**: Inspects installed state, configuration completeness, and safety controls (`armed`, `kill_switch`, `mode`) from the journal.
- **`recover`**: Restores missing seed config files without overwriting operator data. It does not roll back releases; release rollback is the coordinated cutover path in [Update Runbook](UPDATE_RUNBOOK.md).

For Docker MT5, an open `127.0.0.1:18812` confirms only TCP reachability. Bootstrap and `verify` use the runtime venv to check `initialize`, `version` and `terminal_info` with a 10-second probe deadline. `MT5_BOOTING` means the port is closed; `MT5_IPC_UNAVAILABLE` means TCP opened but the probe failed or timed out (bootstrap `PARTIAL`). Inspect the terminal and bridge before retrying `verify`. `MT5_ACCOUNT_LOGIN_PENDING` means terminal IPC worked but a connected account was not observed (bootstrap `INSTALLED` if other components have no failures); check the broker connection and sign in via the terminal if needed. Both conditions keep `verify` `DEGRADED`. `MT5_READY` does not verify the intended account binding or grant trading permission.

Releases up to `v0.3.19` report only the port probe as `mt5_rpyc_port_open`/`rpyc_ready`; they have no `MT5_IPC_UNAVAILABLE`, `MT5_ACCOUNT_LOGIN_PENDING` or `MT5_ACCOUNT_AUTH_FAILED` outcome. Treat their MT5 layer as reachability evidence only.

## MT5 container restart, Wine and terminal boundary

- `scripts/mt5_container.sh` starts the container `forex-mt5` (`FOREX_AI_MT5_CONTAINER_NAME`) from the image pinned in `config/mt5_image.txt` (overridable via `FOREX_AI_MT5_IMAGE`), enforces default resource bounds (`FOREX_AI_MT5_MEMORY_LIMIT=2g`, `FOREX_AI_MT5_PIDS_LIMIT=256`; set `none` to disable) so a stalled Wine/MT5 process cannot OOM-kill the host, persists the Wine prefix in the named volume `forex-mt5-wineprefix` (`FOREX_AI_MT5_VOLUME`, mounted at `FOREX_AI_MT5_WINE_MOUNT`, default `/opt/wineprefix`), and publishes RPyC on `127.0.0.1:18812` (`FOREX_AI_MT5_PORT`) plus noVNC/UI (`FOREX_AI_MT5_UI_PORT`, `FOREX_AI_MT5_VNC_PORT`) on loopback. It is Linux/Docker-only; Windows uses the native terminal.
- The upstream `lprett/mt5linux` image is not restart-safe: init recreates the server FIFO without removing stale state, and the config step returns exit `1` on non-first runs under `set -e`. `scripts/mt5_container_entrypoint.sh` guards each patch for file presence, removes the stale FIFO before `mkfifo`, and normalises that step to `test "$FIRST_RUN" || return 0` before executing `main.sh`. Set `FOREX_AI_MT5_ENTRYPOINT_MODE=auto` (default: applies the wrapper for `*mt5linux*` images and preserves the native entrypoint for Wine 10/11 or alternative MT5 images), `lprett-wrapper`, or `image-default`.
- The helper is copied into the container only when `mt5_container.sh` creates it; `start` and `restart` reuse an existing container. Use `scripts/mt5_container.sh recreate` inside an authorized maintenance window to replace only the container while preserving the named Wine volume, and `scripts/mt5_container.sh doctor` to inspect image, entrypoint mode, ports and container `wine --version`.
- The MT5 terminal build and Wine version come from the selected image plus the vendor updater; slower Wine 10/11 handshakes can tune `MT5_RPYC_TIMEOUT_SECONDS` (default `30`, range `5–300`) and `MT5_INIT_TIMEOUT_MS` (range `1000–300000`). The operator may see a new build or a visible terminal window without working IPC. Never infer recovery from the port, the window, or a downloaded build. Record the observed build/Wine pair with the install or recovery receipt, and do not swap the image or wineprefix volume outside an approved change.

## Environment separation: demo versus live

- One installation owns one operator home, configuration directory, journal, Wine volume and unit set. A demo environment and a live environment must not share any of them; use separate OS users (and preferably separate hosts) with separate account bindings.
- Demo acceptance comes first: bind a demo account, prove the MT5/readiness statuses, news ingest, worker ACK and zero exposure, then obtain separate Owner authorization before any live binding or live control change.
- Scheduled updates are demo-only; manual `UPDATE NOW` is not. Both allow open positions and pending orders protected by broker-side SL/TP. Both require a bound account and block unresolved execution (`SEND_STARTED`, `UNKNOWN`) or unverifiable broker inventory (`SCHEDULED_UPDATE_BROKER_UNVERIFIED`). See the [update runbook](UPDATE_RUNBOOK.md) for the separate supervised `deploy_local.sh` path. A demo-soaked host is not evidence of live eligibility.
- Installation never changes the saved trading controls: a fresh journal starts `armed=0`, `kill_switch=1` with execution disabled, and no install or update step performs ARM, DISARM, KILL or a broker order.

## Installation acceptance

Record the following before calling an installation complete; never substitute a later success for a failed step.

1. Installer outcome: exit `0 OPERATIONAL`, `2 INSTALLED` or `3 PARTIAL`, plus the component states and any failed component. `PARTIAL` is not a pass.
2. MT5 evidence: the exact readiness status, not the port alone. `MT5_READY` is required for a ready claim; `MT5_IPC_UNAVAILABLE`, `MT5_ACCOUNT_LOGIN_PENDING` and `MT5_ACCOUNT_AUTH_FAILED` are not ready.
3. Account: a reviewed binding preview, confirmation with the independently copied fingerprint, and a readback in the service context. Binding is not ARM and does not enable execution.
4. Controls and identity: `armed=0`, `kill_switch=1`, execution disabled, no orders, and Core/Owner/Monitor/UI release identity matching the installed tag and SHA.
5. News and workers: `202` ingest readback against the configured sender, `forex-ai-macro-pass1` enabled, expected timers enabled, and no failed units.
6. Receipt: date, platform, command, exit code, component states and explicit skips — stored outside the product artifact and without secrets or account identifiers.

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
