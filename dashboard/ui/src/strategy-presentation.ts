/** Package-driven presentation helpers. No strategy-ID tables.
 *
 * Every configured strategy is a self-contained Strategy Package whose id is
 * `<instrument>_<timeframe>_<slug>`. Labels, grouping, symbol scope and lifecycle
 * are derived from that catalog identity and the compiled instance config, never
 * from a hardcoded list of legacy strategy ids, aliases or retired names.
 */
import {canonicalSymbol} from "./symbol-contract.mjs";

export type StrategyGroupId = string;

export interface StrategyScope {
  id: StrategyGroupId;
  title: string;
}

const TIMEFRAME_PREFIX = /^[a-z0-9]+_(mn|m|h|d|w)[1-9][0-9]*_/;
const TIMEFRAME_PATTERN = /^(MN|M|H|D|W)[1-9][0-9]*$/;

function titleCase(slug: string): string {
  return slug
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase())
    .trim();
}

/** Package slug without its `<instrument>_<timeframe>_` prefix, title-cased. */
export function strategyLabel(strategyType: string): string {
  const raw = String(strategyType || "").trim();
  if (!raw) return "";
  const slug = raw.replace(TIMEFRAME_PREFIX, "");
  return titleCase(slug || raw);
}

/** Backwards-compatible read-only label map shape (derived on demand). */
export const TITLES: Record<string, string> = new Proxy({} as Record<string, string>, {
  get: (_target, key) => (typeof key === "string" ? strategyLabel(key) : undefined),
  has: () => true,
});

/** Lifecycle truth comes from the sealed catalog/config snapshot, never an ID list. */
export function isRetiredStrategy(strategyType: string, retired: readonly string[] = []): boolean {
  return Boolean(strategyType) && retired.includes(strategyType);
}

function normalizedTimeframe(timeframe: string | null | undefined): string {
  const value = typeof timeframe === "string" ? timeframe.trim().toUpperCase() : "";
  return TIMEFRAME_PATTERN.test(value) ? value : "";
}

/** Package scope group: one group per instrument and decision timeframe. */
export function strategyScope(
  strategyType: string,
  symbols: readonly string[] | null | undefined,
  timeframe?: string | null,
): StrategyScope {
  const scoped = configuredSymbols(symbols);
  const instrument = scoped.length === 1 ? scoped[0] : "UNSCOPED";
  const tf = normalizedTimeframe(timeframe);
  const title = instrument + (tf ? " · " + tf : "");
  return {id: instrument + "|" + (tf || "-"), title};
}

export function strategyGroupId(
  strategyType: string,
  symbols: readonly string[] | null | undefined = null,
  timeframe: string | null | undefined = null,
): StrategyGroupId {
  return strategyScope(strategyType, symbols, timeframe).id;
}

/** Only the configured instance symbols, never inferred fallback or supported-universe metadata. */
export function configuredSymbols(symbols: readonly string[] | null | undefined): string[] {
  if (!Array.isArray(symbols)) return [];
  const unique: string[]=[];
  for (const raw of symbols) {
    if (typeof raw !== "string" || !raw.trim()) continue;
    const canonical=canonicalSymbol(raw.trim());
    if (canonical && !unique.includes(canonical)) unique.push(canonical);
  }
  return unique;
}

export function strategyDisplayName(strategyType: string, symbols: readonly string[] | null | undefined, timeframe: string | null | undefined): string {
  const base = strategyLabel(strategyType);
  const scoped = configuredSymbols(symbols);
  const tf = normalizedTimeframe(timeframe);
  if (scoped.length !== 1) return base + (scoped.length ? " · MULTI-SYMBOL" : " · SYMBOL UNASSIGNED");
  return scoped[0] + " " + base + (tf ? " " + tf : " · TIMEFRAME UNASSIGNED");
}
