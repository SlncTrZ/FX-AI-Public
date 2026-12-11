/** Deterministic UTC 4h broker observations. Never synthesize equity from trades. */
export const FOUR_HOURS_MS = 4 * 60 * 60 * 1000;

export interface EquityTimeBounds {startMs: number; endMs: number}

export interface EquitySample4H {
  bucket_start_utc: string;
  captured_at_utc: string;
  equity: number;
  balance: number;
  currency: string;
  status: "OBSERVED";
}

interface ChartLayout {
  width: number;
  height: number;
  padL: number;
  padR: number;
  padT: number;
  padB: number;
  baseV0: number | null | undefined;
  /** Optional extra values (W7 detail line) only widen the shared Y domain;
   *  absent, the 4h chart is byte-for-byte identical in behaviour. */
  extraValues?: number[];
  /** Shared UTC timeline when 4h samples and raw broker snapshots overlay. */
  timeBounds?: EquityTimeBounds | null;
}

export function formatUtcBucket(value: string | number): string {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "—";
  return `${String(date.getUTCDate()).padStart(2, "0")}/${String(date.getUTCMonth() + 1).padStart(2, "0")} ${String(date.getUTCHours()).padStart(2, "0")}:${String(date.getUTCMinutes()).padStart(2, "0")} UTC`;
}

export function normalizeObservedSamples(values: EquitySample4H[] | null | undefined): EquitySample4H[] {
  const valid = new Map<number, EquitySample4H>();
  for (const p of values ?? []) {
    if (!p || p.status !== "OBSERVED" ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(p.bucket_start_utc) ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(p.captured_at_utc)) continue;
    const bucket = Date.parse(p.bucket_start_utc);
    const captured = Date.parse(p.captured_at_utc);
    if (!Number.isFinite(bucket) || bucket % FOUR_HOURS_MS !== 0 ||
        !Number.isFinite(captured) || captured < bucket || captured - bucket >= 5 * 60 * 1000 ||
        !Number.isFinite(p.equity) || !Number.isFinite(p.balance) ||
        typeof p.currency !== "string" || !p.currency) continue;
    // The backend is immutable per bucket. First wins defensively on bad duplicate payloads.
    if (!valid.has(bucket)) valid.set(bucket, p);
  }
  return [...valid.entries()].sort(([a], [b]) => a - b).map(([, p]) => p);
}

/** One real UTC time axis for all observed equity series, never a synthesized sample. */
export function equityOverlayTimeBounds(
  samples: EquitySample4H[] | null | undefined,
  missingBuckets: string[] | null | undefined,
  rawSnapshotTimesMs: readonly number[] | null | undefined,
): EquityTimeBounds | null {
  const timestamps = [
    ...normalizeObservedSamples(samples).map(p => Date.parse(p.bucket_start_utc)),
    ...(missingBuckets ?? []).map(s => Date.parse(s))
      .filter(n => Number.isFinite(n) && n % FOUR_HOURS_MS === 0),
    ...(rawSnapshotTimesMs ?? []),
  ].filter(Number.isFinite);
  return timestamps.length ? {startMs: Math.min(...timestamps), endMs: Math.max(...timestamps)} : null;
}

export function buildEquity4hChart(
  input: EquitySample4H[] | null | undefined,
  missingBuckets: string[] | null | undefined,
  layout: ChartLayout,
) {
  const pts = normalizeObservedSamples(input);
  const {width, height, padL, padR, padT, padB, baseV0} = layout;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const times = pts.map(p => Date.parse(p.bucket_start_utc));
  const missingTimes = (missingBuckets ?? []).map(s => Date.parse(s))
    .filter(n => Number.isFinite(n) && n % FOUR_HOURS_MS === 0);
  const ownMinTime = times.length ? times[0] : null;
  const ownMaxTime = times.length ? Math.max(times[times.length - 1], ...missingTimes.filter(n => n >= times[0])) : null;
  const shared = layout.timeBounds;
  const validShared = shared && Number.isFinite(shared.startMs) && Number.isFinite(shared.endMs)
    && shared.endMs >= shared.startMs;
  const minTime = validShared ? Math.min(shared.startMs, ownMinTime ?? shared.startMs) : ownMinTime;
  const maxTime = validShared ? Math.max(shared.endMs, ownMaxTime ?? shared.endMs) : ownMaxTime;
  const values = pts.flatMap(p => [p.equity, p.balance]);
  if (baseV0 !== null && baseV0 !== undefined && Number.isFinite(baseV0)) values.push(baseV0);
  if (layout.extraValues) values.push(...layout.extraValues.filter(Number.isFinite));
  const minimum = values.length ? Math.min(...values) : 0;
  const maximum = values.length ? Math.max(...values) : 1;
  const pad = Math.max((maximum - minimum) * 0.14, 1);
  const minY = Math.floor(minimum - pad);
  const maxY = Math.ceil(maximum + pad);
  const yV0 = baseV0 !== null && baseV0 !== undefined && Number.isFinite(baseV0)
    ? padT + (1 - (baseV0 - minY) / (maxY - minY)) * plotH : 0;
  const hasV0 = baseV0 !== null && baseV0 !== undefined && Number.isFinite(baseV0);
  const coords = pts.map(p => {
    const timestamp = Date.parse(p.bucket_start_utc);
    const x = minTime !== null && maxTime !== null && maxTime > minTime
      ? padL + ((timestamp - minTime) / (maxTime - minTime)) * plotW : padL + plotW / 2;
    return {
      x,
      yE: padT + (1 - (p.equity - minY) / (maxY - minY)) * plotH,
      yB: padT + (1 - (p.balance - minY) / (maxY - minY)) * plotH,
      p,
    };
  });
  const segments: typeof coords[] = [];
  for (const coord of coords) {
    const previous = segments[segments.length - 1]?.at(-1);
    if (!previous || Date.parse(coord.p.bucket_start_utc) - Date.parse(previous.p.bucket_start_utc) !== FOUR_HOURS_MS) {
      segments.push([coord]);
    } else {
      segments[segments.length - 1].push(coord);
    }
  }
  const pathFor = (key: "yE" | "yB") => segments.map(segment => segment
    .map((c, i) => `${i ? "L" : "M"} ${c.x.toFixed(1)} ${c[key].toFixed(1)}`).join(" ")).join(" ");
  const areaPaths = hasV0 ? segments.filter(segment => segment.length > 1).map(segment => {
    const first = segment[0], last = segment[segment.length - 1];
    const line = segment.map((c, i) => `${i ? "L" : "M"} ${c.x.toFixed(1)} ${c.yE.toFixed(1)}`).join(" ");
    return `${line} L ${last.x.toFixed(1)} ${yV0.toFixed(1)} L ${first.x.toFixed(1)} ${yV0.toFixed(1)} Z`;
  }) : [];
  return {
    pts,
    minY, maxY,
    yTicks: Array.from({length: 5}, (_, i) => Math.round(minY + (maxY - minY) * i / 4)),
    hasV0, yV0, coords, areaPaths,
    pathEquity: pathFor("yE"), pathBalance: pathFor("yB"),
    axisStart: minTime, axisMid: minTime !== null && maxTime !== null ? (minTime + maxTime) / 2 : null,
    axisEnd: maxTime,
    missingCount: missingTimes.length,
  };
}
