export type GraphType = "strategy" | "symbol" | "candidate" | "risk" | "intent" | "execution";
export interface GraphNode {id:string;type:GraphType;label:string;[key:string]:unknown}
export interface GraphEdge {id:string;source:string;target:string;relation:string}
export interface GraphResponse {
  schema_version:number;source:string;generated_at:string;scope:{kind:string;limit:number;selected_candidates:number;total_candidates:number;risk_evaluated_in_sample:number;risk_approved_in_sample:number};
  nodes:GraphNode[];edges:GraphEdge[];
  summary:{visible_nodes:number;visible_edges:number;strategies:{id:string;count:number}[];visible_intents_by_state:Record<string,number>;visible_risk_approval_rate:number|null}
}
export interface Quote {id:number;type:string;symbol:string;bid:number;ask:number;spread:number;broker_time_ms:number;received_ms:number;age_at_receive_ms:number}
export interface TickHistoryStatus {symbol:string;state:"UPDATED"|"NO_NEW_TICKS"|"READ_ERROR";observed_ms:number}
export interface TickSnapshot {stream_epoch?:string;stream_state?:string;latest_id?:number;server_now_ms:number;quotes?:Quote[];history?:Quote[];history_status?:TickHistoryStatus[]}
export interface StatusPayload {
 observed_at:string;infrastructure:string;
 account:{type:string;bound:boolean;age_seconds:number|null;financials:{balance:number|null;equity:number|null;currency:string}|null};
 control:{armed:boolean;kill_switch:boolean;execution_enabled:boolean;entries_allowed_by_control:boolean;reason:string;expiry:string|null};
 health:{healthy:boolean;heartbeat_age_seconds:number|null;db_integrity:string;unresolved_intents:number;reasons:string[]};
 metrics:{uncertain_orders:number;external_positions:number;audit_24h:number};
 ticks:{stream_state:string;last_poll_ms:number|null;last_received_ms:number|null;overflows:number;quotes:Quote[];symbols:string[];history_status?:TickHistoryStatus[]};
 services:{name:string;unit:string;status:string}[];release:{version:string}
}
export type DecisionState = "REVIEWED" | "UNAVAILABLE" | "NOT_CONFIGURED" | "NOT_EVALUATED";
export interface RegimeDecision {
 symbol:string;regime:"UPTREND"|"DOWNTREND"|"SIDEWAY"|"UNCERTAIN";
 quant_regime:string;model_regime:string|null;confidence:number|null;choice_probability?:number|null;
 market_state?:string;tick_age_seconds?:number|null;cache_hit?:boolean;confirmed_for_trading?:boolean;
 d3_state?:"REVIEWED"|"UNAVAILABLE"|"NOT_CONFIGURED"|"NOT_EVALUATED";d3_observation_only?:boolean;
 decision_state?:DecisionState;model_name?:string|null;
 reason_code:string;closed_h1_utc:string|null;feature_fingerprint:string;
 model_fingerprint:string;latency_ms:number;age_seconds:number|null;h1_age_seconds?:number|null;
 observed_at:string;policy_version:string;
}
export interface RegimeResponse {source:"forex_ai_regime_audit";generated_at:string;regimes:RegimeDecision[]}
export interface ConfluenceDecision {
 candidate_id:string;strategy_id:string;symbol:string;regime:string;
 score:number;alignment_points:number;value_points:number;
 momentum_points:number;trigger_points:number;risk_multiplier:string;
 verdict:"FULL"|"REDUCE"|"VETO";reason_code:string;
 model_fingerprint:string;input_fingerprint:string;latency_ms:number;
 model_name?:string|null;decision_state?:DecisionState;
 observed_at:string;policy_version:string;
}
export interface ConfluenceResponse {
 source:"forex_ai_confluence_audit";generated_at:string;
 decisions:ConfluenceDecision[];
}
export interface OperatorEvent {time:string;level:string;component:string;event:string;details:string}

export type MatrixState="BULL"|"BEAR"|"NEUTRAL"|"UNKNOWN"|"STALE"|"NA";
export interface MatrixCell {
 indicator:string;state:MatrixState;met:boolean;value:number|null;core:boolean;
 rule:string;closed_utc:string|null;
}
export interface MatrixStrategy {
 strategy_id:string;label:string;timeframe:"M5"|"M15";
 enabled:boolean;eligible:boolean;cells:MatrixCell[];
}
export interface SymbolMatrix {
 symbol:string;market_state:string;observed_at:string;
 age_seconds:number;diagnostic_only:true;rows:MatrixStrategy[];
}
export interface SignalMatrixResponse {
 source:"forex_ai_signal_matrix_audit";generated_at:string;policy_version:string;
 columns:{id:string;label:string;description:string}[];
 matrices:SymbolMatrix[];
}

export interface ShadowComponent {id:string;points:number;available:number;max:number}
export interface ShadowScenario {
 direction:"BUY"|"SELL";score:number;available_points:number;
 setup_complete:boolean;components:ShadowComponent[];
}
export interface ShadowRow {
 strategy_id:string;enabled:boolean;eligible:boolean;
 verdict:"STALE"|"NOT_APPLICABLE"|"DISABLED"|"INSUFFICIENT_EVIDENCE"|"NO_COMPLETE_SETUP"|"SHADOW_THRESHOLD_MET"|"BELOW_THRESHOLD";
 best_direction:"BUY"|"SELL"|null;best_score:number|null;scenarios:ShadowScenario[];
}
export interface ShadowSymbol {
 symbol:string;market_state:string;observed_at:string;age_seconds:number;
 diagnostic_only:true;rows:ShadowRow[];
}
export interface ShadowScoreResponse {
 source:"forex_ai_shadow_score_audit";generated_at:string;policy_version:string;
 threshold:number;weights:Record<string,number>;diagnostic_only:true;
 scores:ShadowSymbol[];
}

export type WallCellState="BULL"|"BEAR"|"NEUTRAL"|"UNKNOWN"|"STALE";
export interface WallCell {indicator:string;state:WallCellState;value:number|null;rule:string;closed_utc:string|null;pattern_present:boolean}
export interface WallFrame {timeframe:"M1"|"M5"|"M15"|"H1";cells:WallCell[]}
export interface WallReview {status:"REVIEWED"|"UNAVAILABLE";choice:"BULLISH"|"BEARISH"|"MIXED"|"NO_SIGNAL"|null;confidence:number|null;choice_probability:number|null}
export interface WallSymbol {symbol:string;market_state:string;age_seconds:number;observed_at:string;timeframes:WallFrame[];review:WallReview|null;diagnostic_only:true}
export interface WallResponse {source:"forex_ai_signal_wall_audit";policy_version:string;generated_at:string;columns:{id:string;description:string}[];walls:WallSymbol[];diagnostic_only:true}

export interface NewsPass1Asset {
 asset: "XAUUSD" | "BTCUSD";
 direction: "BUY" | "SELL" | "NONE";
 impact_score: number | null;
 direction_confidence: number | null;
 passed: boolean;
 reason: string;
 macro_flow_id?: string | null;
 meteor_id?: string | null;
}

export interface NewsItem {
 fingerprint:string;source:string;headline:string;
 status:"REVIEWED"|"D3_UNAVAILABLE"|"INGESTED"|"RESEARCH_ONLY";published_at:string;reviewed_at:string;
 research_text?:string;
 relevance:{xau:number|null;btc:number|null};
 news_id?:string;
 pass1?:{xau?:NewsPass1Asset;btc?:NewsPass1Asset};
}

export interface MacroFlowProjection {
 macro_flow_id: string;
 news_id: string;
 asset: string;
 meteor_id: string;
 published_at_utc?: string | null;
 ingested_at_utc?: string | null;
 headline: string;
 source_title?: string | null;
 pass1: {
  direction: string;
  impact_score: number | null;
  direction_confidence: number | null;
  status: string;
  passed: boolean;
  reason: string | null;
 };
 proposed_order?: Record<string, unknown> | null;
 candles_sha256?: string | null;
 snapshot_fingerprint?: string | null;
 pass2: {
  verdict: string | null;
  confidence: number | null;
  status: string;
  passed: boolean | null;
  reason: string | null;
  threshold: number | null;
  authority?: "ADVISORY_ONLY" | "MODEL_GATE";
  execution_effect?: boolean;
 };
 stage: string;
 stage_reason?: string | null;
 seq: number;
 updated_at_utc: string;
}
export interface NewsResponse {
 source:"forex_ai_news_relevance_audit";policy_version:string;
 generated_at:string;news:NewsItem[];thresholds:{dismiss:number;meteor:number};
 diagnostic_only:true;
}

export type OrbitalKind="signal"|"position"|"news";
export interface OrbitalNode{
 id:string;kind:OrbitalKind;symbol:string;side:"BUY"|"SELL"|null;
 state:string;strength:number;occurred_at:string;candidate_id:string|null;
 strategy_id:string|null;label:string;provenance:string;linked_signal_id?:string|null;
}
export interface OrbitalResponse {
 source:"forex_ai_orbital_audit";policy_version:string;generated_at:string;
 min_stars:80;max_stars:350;nodes:OrbitalNode[];evidence_count:number;
 diagnostic_only:true;
}

export type RunMode = "trade" | "shadow";
export type AppliedMode = "trade" | "shadow" | "pending" | "unknown";
export type ScopeBlockReason = "SYMBOL_SCOPE_UNASSIGNED" | "SYMBOL_SCOPE_MULTIPLE" | "DECISION_TIMEFRAME_UNASSIGNED";
export type CertificateBlockReason =
  | "PACKAGE_PIN_REQUIRED"
  | "CERTIFICATE_MISSING" | "CERTIFICATE_CATALOG_INVALID"
  | "CERTIFICATE_BINDING_MISMATCH" | "CERTIFICATE_NOT_YET_VALID"
  | "CERTIFICATE_EXPIRED" | "CERTIFICATE_REVOKED"
  | "CERTIFICATE_REAUTHORIZATION_REQUIRED" | "CERTIFICATE_AUTHORITY_UNAVAILABLE"
  | "CERTIFICATE_CANDIDATE_PREAUTHORIZATION";
export interface StrategyCertificate {
  required: boolean;
  status: "VALID" | "BUILT_IN_EXEMPT" | "PINNED_PACKAGE" | CertificateBlockReason;
  certificate_id?: string;
  expires_at_utc?: string;
  issued_at_utc?: string;
  certificate_fingerprint?: string;
}
export type ReadinessState = CertificateBlockReason
 | ScopeBlockReason
 | "PACKAGE_PIN_REQUIRED"
 | "READY"
 | "SHADOW_ONLY"
 | "DISARMED"
 | "EXECUTION_DISABLED"
 | "PENDING_WORKER_ACK"
 | "WORKER_INCOMPATIBLE"
 | "TERMINAL_BLOCKED"
 | "UNAVAILABLE";

export interface SymbolProvenance {
 canonical: string;
 broker: string | null;
 aliased: boolean;
 source: "EXACT" | "BROKER_ALIAS" | "CONFIGURED" | "UNAVAILABLE";
}

export interface StrategyCapitalProfile {
 taxonomy: "original" | "personal" | "fund" | "custom";
  status?: "FINANCIAL_ACKNOWLEDGED" | "CONFIG_ACKNOWLEDGED" | "SAVED_PREVIEW" | "UNAVAILABLE";
 reason?: string | null;
 config_acknowledged?: boolean;
 financial_acknowledged?: boolean;
 broker_symbol?: string;
 account_currency?: string;
 operating_profile?: {
   taxonomy?: string | null;
   risk_per_trade_pct?: number | string | null;
   sizing_mode?: string | null;
   fixed_volume?: number | string | null;
   level_policy?: string | null;
   capital_basis?: string | null;
   allocated_capital_amount?: number | string | null;
   derisk?: { mode?: string; de_risk_after_losses?: number | string | null; de_risk_factor?: number | string | null; min_effective_risk_pct?: number | string | null } | null;
   caps?: { max_active_orders?: number | string | null; max_risk_per_trade_pct?: number | string | null; max_total_open_risk_pct?: number | string | null; daily_loss_limit_pct?: number | string | null; weekly_loss_limit_pct?: number | string | null; max_drawdown_pct?: number | string | null } | null;
   revision?: number | null;
  } | null;
  risk_per_trade_pct?: number | null;
  owner_sizing_budget?: boolean;
 sizing_mode?: string;
 capital_basis?: string;
 min_lot_floor?: string;
 level_policy?: string;
 fixed_volume?: number | null;
 original_fingerprint?: string;
 effective_fingerprint?: string;
}

export interface StrategyControlItem {
 id: string;
 instance_id?: string;
 strategy_type?: string;
 symbols?: string[];
 decision_timeframe?: string;
 desired_mode: RunMode;
 saved_mode?: RunMode;
 applied_mode?: AppliedMode;
 effective_mode: RunMode | "unavailable";
 scope_block_reason?: ScopeBlockReason | null;
 certificate?: StrategyCertificate;
 certificate_block_reason?: CertificateBlockReason | null;
 package_fingerprint?: string | null;
 preset_fingerprint?: string | null;
 package_state?: "VERIFIED_PIN" | null;
 entry_state: string;
 readiness_state?: ReadinessState;
 trade_allowed?: boolean;
 parameters_fingerprint: string;
 parameters: Record<string, unknown>;
 capital_profile?: StrategyCapitalProfile | null;
 editable_financial_keys?: string[];
 locked_alpha_keys?: string[];
 version?: string;
 evaluation: null | { at: string; symbol?: string; run_mode?: string; reason: string; has_setup: boolean; evidence?: unknown };
 latest_candidate_risk?: null | { at: string; symbol: string; risk_approved: boolean | null; risk_reasons: string[]; result: "RISK_APPROVED" | "RISK_BLOCKED" | "RISK_NOT_EVALUATED" };
}

export interface StrategyPackageCatalogItem {
 strategy_id: string;
 version: string;
 instrument: string;
 decision_timeframe: string;
 signal_clock: string;
 package_fingerprint: string;
 preset_fingerprint: string;
 configured_instances: string[];
 instances?: {instance_id:string; state:"ACTIVE"|"PAUSED"|"DRAINING"|"RETIRED"; instance_fingerprint:string}[];
 state: "REGISTERED" | "CONFIGURED" | "RETIRED";
 trade_allowed: false;
 qualification: "NOT_ESTABLISHED";
 worker_applied: boolean;
}
export interface StrategyPackageCatalog {
 state: "UNAVAILABLE" | "SEALED_VERIFIED_PINS";
 fingerprint: string | null;
 packages: StrategyPackageCatalogItem[];
}
export interface StaleShadowInventoryItem {
 candidate_id: string;
 instance_id: string;
 strategy_id: string;
 symbol: string;
 config_fingerprint: string;
 scope_id: string;
 status?: string;
}
export interface StaleShadowInventory {
 read_only: boolean;
 policy: string;
 state: "AVAILABLE" | "UNAVAILABLE";
 reason?: string | null;
 count: number;
 items: StaleShadowInventoryItem[];
}
export interface StrategyControlsState {
 package_catalog?: StrategyPackageCatalog;
 stale_shadow_inventory?: StaleShadowInventory;
 source: string;
 observed_at: string;
 revision: string;
 saved_revision?: string;
 applied_revision?: string | null;
 applied: boolean;
 compatible?: boolean;
 armed: boolean;
 entries_allowed_by_control: boolean;
 workers?: Record<string, { applied: boolean; capable: boolean; revision: string | null; age_seconds: number | null }>;
 instance_fingerprints?: Record<string, string>;
 strategies: StrategyControlItem[];
}

export interface ExecutionReadinessPayload {
 armed: boolean;
 permission_ready: boolean;
 state: string;
 reasons: string[];
 observed_at?: string;
}

export interface PortfolioComplianceResponse {
 portfolio: {label: "UNAVAILABLE"; reason: string} | {
  label: "LIVE" | "SIMULATED";
  account_budget_total: number;
  account_budget_used: number;
  account_budget_remaining: number;
  external_exposure_risk: number;
  external_position_count: number;
 };
 fund_compliance: {
  status: "COMPLIANT" | "WARNING" | "BREACHED" | "UNAVAILABLE";
  reason?: string;
  effective_headroom?: number;
  effective_floor?: number;
  binding_rule?: string | null;
 };
 hwm?: {
  status: "VERIFIED_SINCE_CHECKPOINT" | "UNAVAILABLE";
  reason?: string;
  updated_at_utc?: string;
  hwm_equity?: number | string;
 };
}
