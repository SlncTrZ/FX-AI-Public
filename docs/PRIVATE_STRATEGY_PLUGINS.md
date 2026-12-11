# Owner-only Mei-Quant-LAB private strategy plugins

Classification: PUBLIC INTERFACE CONTRACT. No proprietary source, research rule,
EA, certification evidence or credential belongs in this repository.

## Ownership

Strategy Packages under `deploy/strategies/` are self-contained public staging candidates and **are not declared
fully optimized, finally accepted or production ready** merely because they are pinned or certified. Runtime/financial/certificate/installation acceptance remains separate. Proprietary strategies from Mei-Quant-LAB must be backed up and
versioned in private storage, not committed or published through FX-AI.

## Recommended on-host layout

Use an operator-owned directory outside the FX-AI source and release trees:

```text
~/.local/share/forex-ai/private_plugins/mei_quant_lab/
  manifest.json
  plugins/
    mei_example/
      adapter.py
```

Set the trusted process environment:
`FOREX_AI_PRIVATE_PLUGINS_MANIFEST` pointing to that manifest. If unset, the
public runtime never loads private plugins. This path must NOT come from UI
input or webhooks.

### Manifest format (illustration only)

```json
{
  "schema_version": 1,
  "plugins": [
    {
      "strategy_id": "mei_example",
      "version": "1.0.0",
      "file": "plugins/mei_example/adapter.py",
      "sha256": "<approved SHA-256 checksum, exactly 64 hex digits>",
      "certification_id": "<Mei-Quant-LAB certification ID>",
      "approval_status": "CERTIFIED_FOR_CONTROLLED_USE"
    }
  ]
}
```

Each adapter must implement `BaseStrategy` and declare
`@register_strategy(..., lab_certification_id=...)` matching the manifest.
Only explicitly listed, valid, SHA-256-pinned local Python files load. Missing
files, path traversal, wrong hashes, duplicate IDs, invalid certification
and metadata mismatch fail closed. This code is trusted Python execution,
**not sandboxed**. A SHA checksum verifies integrity, not permission.

Current loader accepts a standalone hash-pinned adapter file; larger
proprietary implementations may use a separate privately installed package.
Never copy private source or its dependencies into the public source package.

## Promotion process

### Frozen artifact intake before packaging

For LAB certificates that reference `artifacts.source_mq5`, `binary_ex5` and
`set_file`, verify source/binary/set sizes and SHA-256 digests against the
certificate and ledger in private storage before authoring a scoped Strategy
Package. Legacy `scripts/stage_lab_artifacts.py` and `v3/lab_artifacts.py` have
been retired/removed.

Dry-run verifies source/binary/set size and SHA-256 plus source/binary ledger
agreement without writing files. `--apply` copies those exact bytes, the original
certificate and ledger into content-addressed staging with an integrity receipt.
Repeated identical intake is a no-op; changed/corrupt existing contents are
refused rather than overwritten. Destination storage must be private, access
controlled and excluded from Git, releases and public exports.

This is **artifact staging, not strategy installation or certification**. Local
hash agreement does not authenticate the publisher. No `approval_status` is
inferred, no research stage is invented, and no financial policy or frozen
parameter is changed. Intake never creates an instance, registers a plugin,
edits runtime configuration or contacts a broker. The receipt remains
`AWAITING_IMPLEMENTATION_AND_PARITY`, with intended initial mode `shadow`.

### Runtime promotion

1. Freeze research source, certification and performance evidence separately
   under Mei-Quant-LAB's private lineage. Validate MQL5/Python evaluator parity
   where applicable.
2. Register the approved V3 adapter by updating the external manifest and
   checksum; no Git, build, deploy or UI publication is involved.
3. Create a distinct strategy instance with explicit `strategy_type` and
   `run_mode: shadow`. The LAB importer returns only SHADOW plans.
4. Verify symbol/timeframe capability, risk policy, broker lot/SL constraints,
   replay parity, restart persistence and isolation from unrelated strategies.
5. Follow [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#entry-permission-versus-reduce-only-protection) and [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) for current account and instance authorization, expiry and renewal. Research artifact integrity is not an ENTRY grant. Financial authority remains in [Strategy Authority](STRATEGY_AUTHORITY.md).
   A plugin never calls the broker send path directly.

## IP and release hygiene

- `.gitignore` excludes accidental `src/forex_ai/strategy/v3/plugins/mei_quant_lab/`.
- `setup.py` refuses that private subtree in a public Python build;
  `pyproject.toml` excludes it from package discovery.
- `scripts/deploy_local.sh` excludes it from release rsync, as well as `_private`.
- Redact private plugin parameter values and decision evidence from dashboard
  strategy list responses. Owner CAS uses fingerprints; sensitive parameters
  stay in operator-controlled local configuration.
- Validate public Git file lists, wheels/sdists, CI artifacts, release staging,
  backups, log/trace payloads and runtime installed paths before release.
  **Git ignore by itself is not a security boundary.**
- Private files must be backed up with controlled access and version/hash
  lineage. Code updates cannot silently rebind an existing trade or change
  a frozen strategy version.

## Level/Risk integration

LAB adapters register immutable defaults and verified evidence. [Strategy Authority](STRATEGY_AUTHORITY.md) is sole financial policy: Owner adjusts financial risk through separate Operating Profiles; FX-AI enforces account/instance limits. Existing level_policy/native sizing implementations are compatibility, not an exemption. Preserve original preset and Alpha; changed risk does not inherit certified performance. [Certificate Policy](STRATEGY_CERTIFICATE_POLICY.md) governs validity/migration.
