# AI Decision Advisory & Safety Gate

**Classification:** AI Advisory Contract & Configuration Guide.
**Related Contract:** [News Ingest](NEWS_INGEST.md).

---

## 1. Authority Boundary (`ADVISORY_ONLY`)

All AI / LLM integrations in FX-AI operate strictly as **`ADVISORY_ONLY`** telemetry:

- In `src/forex_ai/integration/execution.py`, model `BLOCK`, provider absence, or timeout/exception are audited, while deterministic fresh risk and execution fences remain the authoritative boundary.
- `ALLOW` is not broker permission; `BLOCK` is not an enforced veto. Deterministic request/intent consistency, account binding, `Entry Execution` flag, `ARM`/`KILL`, expiry, fresh risk, and broker preflight remain hard gates.
- Provider failures mark advisory/research outputs `UNAVAILABLE` without breaking deterministic entry safety or position protection.

---

## 2. Multi-Role Provider Configuration

Provider routing is configured via Owner Dashboard (`05 / SETTINGS → AI DECISION`, saved `0o600` to `model-providers.json` and synced to `macro-pass1-d3.env` / `h1-vision.env`):

- **Roles:** **Decision Model**, **Reasoning Model**, and **Vision Model**, each supporting **Primary**, **Fallback 1**, and **Fallback 2** slots (`src/forex_ai/advisory/decision_provider.py`).
- **Fallback behavior:** Triggered on timeout, rate limit, or provider unavailability—never on low confidence or `HTTP 400/401/403`.
- **Candidate jobs:** The candidate path requires `decision_v1`. It skips incompatible slots before sending a prompt; without an eligible slot it reports `CONFIDENCE_PROVENANCE_UNAVAILABLE`. A configured burst fallback may also route around a busy primary. The queue permits up to three attempts for transient failures, waiting 10 then 30 seconds from completion, not from claim. Invalid input, missing confidence provenance and authentication errors are not transient retries. See [operator display](OPERATOR_USER_MANUAL.md) for the separate Candidate and Macro P2 labels.
- **Sanitization:** Outward prompts pass through `intelligence/sanitization.py` to strip credentials, account logins, broker servers, and internal comments.
- **Legacy env compatibility:** `DECISION_MODEL_URL`, `DECISION_MODEL_API_KEY`, `OLLAMA_KEY`, `FOREX_AI_SAFETY_GATE_MODEL`, and `FOREX_AI_SAFETY_GATE_TIMEOUT_SECONDS` remain supported compatibility keys.

---

## 3. H1 Market Intelligence & `H1_VISION_D3_REVIEW`

Quantitative H1 Market Intelligence is cross-checked by `H1_VISION_D3_REVIEW` (`src/forex_ai/market/h1_vision.py`, 5-minute isolated timer):

- **OHLC AI Mode (`transport="openai_ohlc"`):** Automatically selected when `FOREX_AI_H1_VISION_ENDPOINT` targets `/v1` or `/v1/chat/completions` (OpenAI-compatible endpoint with `Bearer` auth). Sends the last **24 closed H1 OHLC bars** plus the current forming bar (`FORMING_INCOMPLETE`, explicitly excluded from trend confirmation).
- **Reasoning Model Support:** `analyze_ohlc` omits `max_tokens` by default (or forwards `FOREX_AI_H1_VISION_MAX_TOKENS` if explicitly set) and allows up to **1 MB** response payload so reasoning models (e.g., `deepseek-v4.1-flash`) can emit `reasoning_content` without truncating final JSON output.
- **Image Vision Mode (`generate` / `chat_prefill`):** Legacy Ollama chart-PNG transports remain supported for allowlisted local endpoints.

---

## 4. Separate Producer/Consumer Paths

- **Calendar blackout:** `MACRO_EVENT_BLACKOUT` checks scheduled events deterministically at scan and before dispatch; model verdicts neither set nor clear the window.
- **Steward Agent v1:** `SHADOW_ONLY` (default) records `STEWARD_ADVISORY_DECISION` without applying it. Opt-in `RANKING_ACTIVE` permits bounded ranking changes; `STEWARD_INTERVENTION` records an applied intervention and `STEWARD_SHADOW_DEMOTION` identifies a shadow-first decision. See [Runtime Policy](RUNTIME_POLICY_CONTRACT.md#steward-agent-v1).
- **Macro Fundamental:** `fx-news` webhook (`202` before any model call) → `forex-ai-macro-pass1` (Pass 1 relevance/direction classification) → Pass 2 frozen closed-bar advisory telemetry. Neither `202` nor `is_tradable=true` grants `ENTRY` permission. Pass 1 direction confidence must come from the provider's explicit confidence or its probability for the selected direction. Before dispatch, match one current flow to one approval receipt, including original publication time, asset, direction, impact, confidence origin and model fingerprint. A legacy number alone is not evidence. Research-only items never enter this path.
- **Independent Observations:** Scanner diagnostics, pre-send classification, Signal Wall review, news relevance, and `H1_VISION_D3_REVIEW` are independent observational streams—never treat persisted legacy advisory rows as active execution vetoes.

---

## 5. Condition Prompt Budget Replay

To benchmark prompt token budgets and choice/confirmation parity on frozen closed-bar observations without contacting MT5:

```bash
# 1. Freeze 12 hashed closed-bar cases (read-only journal)
python scripts/check_advisory_prompt_budget.py freeze \
  --journal <journal-or-snapshot> --cases 12 --output <corpus.json>

# 2. Run replay against a single target model (no fallback)
python scripts/check_advisory_prompt_budget.py run \
  --corpus <corpus.json> --output <receipt.json> \
  --expected-model <effective-model> --max-cases 12 --repeat-baseline 2
```

`PASS` requires every compact input $\le 4{,}000$ reported tokens, reduced aggregate input tokens, consistent baseline repeats (`baseline_repeat_consistent=true`), and 100% choice + confirmation agreement. Missing measurements or incomplete runs yield `INCONCLUSIVE` (exit code `2`).
