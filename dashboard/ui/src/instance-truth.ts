/** Pure TS/ESM multi-instance UI truth helper (no React runtime dependency). Updated: 2026-11-10 16:05. */
import { canonicalSymbol } from "./symbol-contract.mjs";
import type {
  AppliedMode,
  ExecutionReadinessPayload,
  Quote,
  ReadinessState,
  ScopeBlockReason,
  CertificateBlockReason,
  RunMode,
  StrategyControlItem,
  StrategyControlsState,
  StrategyPackageCatalogItem,
  SymbolProvenance,
} from "./types.ts";

export interface PendingStrategyRequest {
  id: string;
  mode: string;
  revision?: string;
}

export interface InstanceControlTruth {
  instanceId: string;
  strategyType: string;
  desiredMode: RunMode;
  savedMode: RunMode;
  appliedMode: AppliedMode;
  effectiveMode: RunMode | "unavailable";
  scopeBlockReason: ScopeBlockReason | null;
  certificateBlockReason: CertificateBlockReason | null;
  readinessState: ReadinessState;
  pendingAck: boolean;
  ackConfirmed: boolean;
  tradeAllowed: boolean;
  assets: string[];
  assetProvenance: SymbolProvenance[];
  decisionTimeframe: string;
  indicators: string[];
  parametersFingerprint: string;
}

export function resolveSymbolProvenance(symbol: string, brokerHint?: string | null): SymbolProvenance {
  const raw = (symbol || "").trim();
  const hint = (brokerHint || "").trim();
  if (!raw && !hint) {
    return { canonical: "", broker: null, aliased: false, source: "UNAVAILABLE" };
  }
  const canonical = canonicalSymbol(raw || hint);
  const broker = hint || (raw !== canonical ? raw : raw || null);
  if (broker && broker !== canonical) {
    return { canonical, broker, aliased: true, source: "BROKER_ALIAS" };
  }
  return { canonical, broker: broker || canonical, aliased: false, source: "EXACT" };
}

export function extractInstanceAssetScope(strategy: StrategyControlItem): string[] {
  if (Array.isArray(strategy.symbols) && strategy.symbols.length > 0) {
    const out: string[] = [];
    for (const sym of strategy.symbols) {
      const clean = canonicalSymbol(String(sym || "").trim());
      if (clean && !out.includes(clean)) out.push(clean);
    }
    if (out.length > 0) return out;
  }
  return [];
}

export function extractInstanceTimeframe(strategy: StrategyControlItem): string {
  const explicit = strategy.decision_timeframe || strategy.parameters?.decision_timeframe;
  if (typeof explicit === "string" && explicit.trim()) {
    return explicit.trim();
  }
  return "";
}

export function extractInstanceIndicators(strategy: StrategyControlItem): string[] {
  const p = strategy.parameters || {};
  const indicators: string[] = [];
  if (p.supertrend_period != null) {
    indicators.push(`ST(${String(p.supertrend_period)},${String(p.supertrend_multiplier ?? 3)})`);
  }
  if (p.stoch_k_period != null) {
    indicators.push(`STOCH(${String(p.stoch_k_period)},${String(p.stoch_d_period ?? 3)})`);
  }
  if (p.stoch_rsi_rsi_period != null) {
    indicators.push(`STOCHRSI(${String(p.stoch_rsi_rsi_period)},${String(p.stoch_rsi_stoch_period ?? 14)})`);
  }
  if (p.cci_period != null) {
    indicators.push(`CCI(${String(p.cci_period)})`);
  }
  if (p.rsi_period != null) {
    indicators.push(`RSI(${String(p.rsi_period)})`);
  }
  if (p.bb_period != null) {
    indicators.push(`BB(${String(p.bb_period)},${String(p.bb_mult ?? 2)})`);
  }
  if (p.kc_mult != null || p.kc_multiplier != null) {
    indicators.push(`KC(${String(p.kc_mult ?? p.kc_multiplier)})`);
  }
  if (p.ema_fast_period != null && p.ema_slow_period != null) {
    indicators.push(`EMA(${String(p.ema_fast_period)}/${String(p.ema_slow_period)})`);
  }
  if (p.m5_ema_fast_period != null && p.m5_ema_slow_period != null) {
    indicators.push(`M5_EMA(${String(p.m5_ema_fast_period)}/${String(p.m5_ema_slow_period)})`);
  }
  if (p.conversion_period != null && p.span_b_period != null) {
    indicators.push(`ICHI(${String(p.conversion_period)},${String(p.base_period ?? 26)},${String(p.span_b_period)})`);
  }
  if (p.h1_ema_fast_period != null && p.h1_ema_slow_period != null && p.require_h1_trend !== false) {
    indicators.push(`H1_EMA(${String(p.h1_ema_fast_period)}/${String(p.h1_ema_slow_period)})`);
  }
  if (p.vol_sma_period != null || p.vol_zscore_period != null) {
    indicators.push(`VOL(${String(p.vol_sma_period ?? p.vol_zscore_period)})`);
  }
  if (indicators.length === 0 && p.atr_period != null) {
    indicators.push(`ATR(${String(p.atr_period)})`);
  }
  return indicators;
}

export function deriveInstanceTruth(
  strategy: StrategyControlItem,
  state: StrategyControlsState,
  readiness?: ExecutionReadinessPayload | null,
  pendingRequest?: PendingStrategyRequest | null,
): InstanceControlTruth {
  const instanceId = strategy.instance_id || strategy.id;
  const strategyType = strategy.strategy_type || strategy.id;
  // Trade authority is projected by the server from the verified pin catalog and
  // the certificate gate; the UI never re-derives it from a strategy-id list.
  const tradeAllowed = strategy.trade_allowed !== false;

  const savedMode: RunMode = (strategy.saved_mode ?? strategy.desired_mode) === "trade" ? "trade" : "shadow";
  const isPendingThis = Boolean(pendingRequest && pendingRequest.id === instanceId);
  const desiredMode: RunMode = isPendingThis
    ? (pendingRequest?.mode === "trade" ? "trade" : "shadow")
    : (strategy.desired_mode === "trade" || strategy.saved_mode === "trade" ? "trade" : "shadow");

  const ackConfirmed =
    state.applied === true &&
    !isPendingThis &&
    (!pendingRequest?.revision || pendingRequest.revision === state.revision);
  const pendingAck = isPendingThis || state.applied !== true;

  let appliedMode: AppliedMode;
  if (ackConfirmed) {
    appliedMode = strategy.applied_mode === "trade" || strategy.applied_mode === "shadow" ? strategy.applied_mode : savedMode;
  } else if (strategy.applied_mode === "trade" || strategy.applied_mode === "shadow") {
    appliedMode = strategy.applied_mode;
  } else if (state.compatible === false) {
    appliedMode = "unknown";
  } else {
    appliedMode = "pending";
  }

  const assets = extractInstanceAssetScope(strategy);
  const decisionTimeframe = extractInstanceTimeframe(strategy);
  const scopeBlockReason: ScopeBlockReason | null = strategy.scope_block_reason ||
    (!assets.length ? "SYMBOL_SCOPE_UNASSIGNED" :
      assets.length !== 1 || strategy.symbols?.length !== 1 ? "SYMBOL_SCOPE_MULTIPLE" :
      !/^(MN|M|H|D|W)[1-9][0-9]*$/.test(decisionTimeframe) ? "DECISION_TIMEFRAME_UNASSIGNED" : null);

  const certificateBlockReason = strategy.certificate_block_reason || null;
  const effectiveMode: RunMode | "unavailable" = scopeBlockReason ? "unavailable" :
    !certificateBlockReason && tradeAllowed &&
    desiredMode === "trade" &&
    savedMode === "trade" &&
    ackConfirmed &&
    appliedMode === "trade" &&
    state.armed === true &&
    state.entries_allowed_by_control === true
      ? "trade"
      : "shadow";

  let readinessState: ReadinessState;
  if (scopeBlockReason) {
    readinessState = scopeBlockReason;
  } else if (certificateBlockReason) {
    readinessState = certificateBlockReason;
  } else if (!tradeAllowed) {
    readinessState = "PACKAGE_PIN_REQUIRED";
  } else if (state.compatible === false) {
    readinessState = "WORKER_INCOMPATIBLE";
  } else if (!ackConfirmed || pendingAck) {
    readinessState = "PENDING_WORKER_ACK";
  } else if (!state.armed) {
    readinessState = "DISARMED";
  } else if (!state.entries_allowed_by_control) {
    readinessState = "EXECUTION_DISABLED";
  } else if (savedMode !== "trade") {
    readinessState = "SHADOW_ONLY";
  } else if (readiness === null) {
    readinessState = "UNAVAILABLE";
  } else if (readiness && readiness.permission_ready === false) {
    readinessState = "TERMINAL_BLOCKED";
  } else {
    readinessState = "READY";
  }

  const assetProvenance = (Array.isArray(strategy.symbols) && strategy.symbols.length > 0 ? strategy.symbols : assets).map((sym) =>
    resolveSymbolProvenance(sym),
  );

  return {
    instanceId,
    strategyType,
    desiredMode,
    savedMode,
    appliedMode,
    effectiveMode,
    scopeBlockReason,
    certificateBlockReason,
    readinessState,
    pendingAck,
    ackConfirmed,
    tradeAllowed,
    assets,
    assetProvenance,
    decisionTimeframe,
    indicators: extractInstanceIndicators(strategy),
    parametersFingerprint: strategy.parameters_fingerprint,
  };
}

export function deriveAllInstanceTruths(
  state: StrategyControlsState,
  readiness?: ExecutionReadinessPayload | null,
  pendingRequest?: PendingStrategyRequest | null,
): InstanceControlTruth[] {
  if (!state || !Array.isArray(state.strategies)) return [];
  return state.strategies.map((s) => deriveInstanceTruth(s, state, readiness, pendingRequest));
}

export function isolateMatrixInputsByAsset(
  canonicalAsset: string,
  histories: Record<string, Quote[]> = {},
  liveTicks: Record<string, Quote | null> = {},
): { history: Quote[]; tick: Quote | null; provenance: SymbolProvenance } {
  const target = canonicalSymbol(canonicalAsset);
  let history: Quote[] = [];
  let matchedHistoryKey: string | null = null;
  if (Array.isArray(histories[target])) {
    history = histories[target];
    matchedHistoryKey = target;
  } else {
    for (const [k, list] of Object.entries(histories)) {
      if (canonicalSymbol(k) === target && Array.isArray(list)) {
        history = list;
        matchedHistoryKey = k;
        break;
      }
    }
  }

  let tick: Quote | null = null;
  let matchedTickKey: string | null = null;
  if (Object.prototype.hasOwnProperty.call(liveTicks, target)) {
    tick = liveTicks[target] ?? null;
    matchedTickKey = target;
  } else {
    for (const [k, q] of Object.entries(liveTicks)) {
      if (canonicalSymbol(k) === target) {
        tick = q ?? null;
        matchedTickKey = k;
        break;
      }
    }
  }

  const brokerHint =
    (tick as (Quote & { broker_symbol?: string }) | null)?.broker_symbol ||
    tick?.symbol ||
    (history.at(-1) as (Quote & { broker_symbol?: string }) | undefined)?.broker_symbol ||
    history.at(-1)?.symbol ||
    (matchedTickKey && matchedTickKey !== target ? matchedTickKey : null) ||
    (matchedHistoryKey && matchedHistoryKey !== target ? matchedHistoryKey : null);

  return {
    history,
    tick,
    provenance: resolveSymbolProvenance(target, brokerHint),
  };
}

export function shouldAcceptPolledState(
  incoming: Pick<StrategyControlsState, "observed_at" | "revision">,
  latestObservedMs: number,
): boolean {
  const at = Date.parse(incoming.observed_at);
  if (!Number.isFinite(at) || at < latestObservedMs) return false;
  return true;
}

export function canEmergencyControl(scope: "CHECKING" | "VIEWER" | "OWNER" | "UNVERIFIED"): boolean {
  return scope === "OWNER";
}

export function canArmControl(
  scope: "CHECKING" | "VIEWER" | "OWNER" | "UNVERIFIED",
  hasStatus: boolean,
  releaseError: string,
  readiness?: ExecutionReadinessPayload | null,
): boolean {
  if (scope !== "OWNER" || !hasStatus || Boolean(releaseError)) return false;
  if (readiness && Array.isArray(readiness.reasons) && readiness.reasons.includes("STRATEGY_CONFIG_PENDING_WORKER_ACK")) {
    return false;
  }
  return true;
}

export function formatAckStatusLabel(truth: InstanceControlTruth, ackLate: boolean): string {
  if (truth.ackConfirmed) return "ACK CONFIRMED";
  return ackLate ? "ACK DELAYED" : "PENDING ACK";
}


/** Dynamic grouping from sealed catalog metadata; never infer scope from IDs. */
export function groupPackageCatalog(packages: readonly StrategyPackageCatalogItem[]) {
  const groups = new Map<string, StrategyPackageCatalogItem[]>();
  for (const item of packages) {
    const key = item.instrument + " · " + item.decision_timeframe;
    const rows = groups.get(key);
    if (rows) rows.push(item);
    else groups.set(key, [item]);
  }
  return Array.from(groups, ([label, items]) => ({label, items}));
}
