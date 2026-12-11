import type {EquityTimeBounds} from "./equity-4h";

/** Detail line from raw broker account snapshots (`points` of /api/equity-history).
 *
 * Frontend-only (W7): the backend already returns the 500 latest `accounts`
 * snapshots; the 4h chart just never drew them. This module draws them as an
 * extra line next to the 4h line. It never synthesizes, interpolates or
 * backfills: a raw gap longer than RAW_GAP_BREAK_MS breaks the line, exactly
 * like a missing 4h bucket breaks the 4h line. No invented NOW/V0 points.
 *
 * Coverage honesty: the backend handler calls read_equity_history() with its
 * defaults and ignores query params, so the 500-point default stands
 * (~2h at ~16s/snapshot, NOT 24h). Callers must label the line with the real
 * span from the data (startMs/endMs), never with a claimed window.
 */
export interface RawEquitySnapshot {
  id: number;
  time: string;
  balance: number;
  equity: number;
  margin?: number;
  free_margin?: number;
}

/** A raw gap longer than this breaks the detail line instead of bridging it. */
export const RAW_GAP_BREAK_MS = 5 * 60 * 1000;

export interface NormalizedRawSnapshot {
  id: number;
  timeMs: number;
  time: string;
  equity: number;
  balance: number;
}

export function normalizeRawSnapshots(values: RawEquitySnapshot[] | null | undefined): NormalizedRawSnapshot[] {
  const byId = new Map<number, NormalizedRawSnapshot>();
  for (const p of values ?? []) {
    if (!p || !Number.isFinite(p.id)) continue;
    const timeMs = Date.parse(p.time);
    if (!Number.isFinite(timeMs) || !Number.isFinite(p.equity) || !Number.isFinite(p.balance)) continue;
    // First wins on a duplicate id (same snapshot); ids are unique per row.
    if (!byId.has(p.id)) byId.set(p.id, {id: p.id, timeMs, time: p.time, equity: p.equity, balance: p.balance});
  }
  return [...byId.values()].sort((a, b) => a.timeMs - b.timeMs || a.id - b.id);
}

export interface DetailChartLayout {
  width: number;
  height: number;
  padL: number;
  padR: number;
  padT: number;
  padB: number;
  /** Shared Y domain with the 4h chart (same currency, one axis). */
  minY: number;
  maxY: number;
  /** Shared X axis with the 4h series; raw coverage remains independently reported. */
  timeBounds?: EquityTimeBounds | null;
}

export function buildEquityDetailChart(
  input: RawEquitySnapshot[] | null | undefined,
  layout: DetailChartLayout,
) {
  const pts = normalizeRawSnapshots(input);
  const {width, height, padL, padR, padT, padB, minY, maxY} = layout;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;
  const startMs = pts.length ? pts[0].timeMs : null;
  const endMs = pts.length ? pts[pts.length - 1].timeMs : null;
  const shared = layout.timeBounds;
  const validShared = shared && Number.isFinite(shared.startMs) && Number.isFinite(shared.endMs)
    && shared.endMs >= shared.startMs;
  const axisStartMs = validShared ? Math.min(shared.startMs, startMs ?? shared.startMs) : startMs;
  const axisEndMs = validShared ? Math.max(shared.endMs, endMs ?? shared.endMs) : endMs;
  const coords = pts.map(p => {
    const x = axisStartMs !== null && axisEndMs !== null && axisEndMs > axisStartMs
      ? padL + ((p.timeMs - axisStartMs) / (axisEndMs - axisStartMs)) * plotW : padL + plotW / 2;
    return {
      x,
      yE: padT + (1 - (p.equity - minY) / (maxY - minY)) * plotH,
      yB: padT + (1 - (p.balance - minY) / (maxY - minY)) * plotH,
      p,
    };
  });
  // Own time domain (raw span), own segments: a raw gap breaks the line.
  const segments: typeof coords[] = [];
  let gapBreaks = 0;
  for (const coord of coords) {
    const previous = segments[segments.length - 1]?.at(-1);
    if (!previous || coord.p.timeMs - previous.p.timeMs > RAW_GAP_BREAK_MS) {
      if (previous) gapBreaks += 1;
      segments.push([coord]);
    } else {
      segments[segments.length - 1].push(coord);
    }
  }
  const pathFor = (key: "yE" | "yB") => segments.map(segment => segment
    .map((c, i) => `${i ? "L" : "M"} ${c.x.toFixed(1)} ${c[key].toFixed(1)}`).join(" ")).join(" ");
  return {
    pts,
    coords,
    pathEquity: pathFor("yE"),
    pathBalance: pathFor("yB"),
    count: pts.length,
    startMs,
    endMs,
    gapBreaks,
  };
}
