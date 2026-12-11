import test from "node:test";
import assert from "node:assert/strict";
import {buildEquityDetailChart, normalizeRawSnapshots, RAW_GAP_BREAK_MS} from "../src/equity-detail.ts";
import {buildEquity4hChart} from "../src/equity-4h.ts";

const layout = {width: 820, height: 220, padL: 68, padR: 24, padT: 18, padB: 34, minY: 900, maxY: 1100};
const snap = (id, iso, equity, balance) => ({id, time: iso, equity, balance});

test("Raw snapshots sort by time, drop invalid rows, dedupe by id", () => {
  const pts = normalizeRawSnapshots([
    snap(3, "2026-11-20T00:00:30.000000+00:00", 1010, 1000),
    snap(1, "2026-11-20T00:00:00.000000+00:00", 1000, 1000),
    snap(2, "2026-11-20T00:00:15.000000+00:00", 1005, 1000),
    snap(2, "2026-11-20T00:00:15.000000+00:00", 9999, 9999),
    snap(4, "not-a-date", 1015, 1000),
    snap(5, "2026-11-20T00:01:00.000000+00:00", Infinity, 1000),
    snap(6, "2026-11-20T00:01:15.000000+00:00", 1015, Number.NaN),
  ]);
  assert.deepEqual(pts.map((p) => p.id), [1, 2, 3]);
  assert.equal(pts[1].equity, 1005);
  assert.equal(pts[0].timeMs, Date.parse("2026-11-20T00:00:00.000000+00:00"));
});

test("Detail line uses its own time domain and the shared Y domain", () => {
  const chart = buildEquityDetailChart([
    snap(1, "2026-11-20T00:00:00Z", 1000, 1000),
    snap(2, "2026-11-20T00:00:30Z", 1100, 1000),
  ], layout);
  assert.equal(chart.count, 2);
  assert.equal(chart.startMs, Date.parse("2026-11-20T00:00:00Z"));
  assert.equal(chart.endMs, Date.parse("2026-11-20T00:00:30Z"));
  // First point at left pad, last at right pad; equity 1000 -> bottom of range.
  assert.equal(chart.coords[0].x, 68);
  assert.equal(chart.coords[1].x, 820 - 24);
  assert.ok(chart.coords[1].yE < chart.coords[0].yE);
  assert.equal(chart.pathEquity.match(/L /g)?.length, 1);
  assert.equal(chart.gapBreaks, 0);
});

test("A raw gap longer than 5 minutes breaks the line, never bridges it", () => {
  assert.equal(RAW_GAP_BREAK_MS, 5 * 60 * 1000);
  const chart = buildEquityDetailChart([
    snap(1, "2026-11-20T00:00:00Z", 1000, 1000),
    snap(2, "2026-11-20T00:00:16Z", 1005, 1000),
    snap(3, "2026-11-20T00:10:00Z", 1010, 1000),
  ], layout);
  assert.equal(chart.gapBreaks, 1);
  assert.equal(chart.pathEquity.split("M ").length - 1, 2);
  assert.equal(chart.pathEquity.match(/L /g)?.length, 1);
});

test("Empty input draws nothing; a single snapshot is one marker, no line", () => {
  const empty = buildEquityDetailChart([], layout);
  assert.equal(empty.count, 0);
  assert.equal(empty.pathEquity, "");
  assert.equal(empty.startMs, null);
  const single = buildEquityDetailChart([snap(1, "2026-11-20T00:00:00Z", 1000, 1000)], layout);
  assert.equal(single.count, 1);
  assert.equal(single.coords[0].x, 68 + (820 - 68 - 24) / 2);
  assert.equal(single.pathEquity.includes("L "), false);
});

test("4h and raw series use the same X coordinate for the same broker timestamp", () => {
  const startMs = Date.parse("2026-11-13T00:00:00Z");
  const endMs = Date.parse("2026-11-13T05:00:00Z");
  const timeBounds = {startMs, endMs};
  const sample = hour => ({
    bucket_start_utc:`2026-11-13T${String(hour).padStart(2, "0")}:00:00Z`,
    captured_at_utc:`2026-11-13T${String(hour).padStart(2, "0")}:02:00Z`,
    status:"OBSERVED", equity:1000, balance:1000, currency:"USD",
  });
  const fourHour = buildEquity4hChart([sample(0), sample(4)], [], {...layout, baseV0:1000, timeBounds});
  const raw = buildEquityDetailChart([
    snap(1,"2026-11-13T04:00:00Z",1010,1000),
    snap(2,"2026-11-13T05:00:00Z",1020,1000),
  ], {...layout, timeBounds});
  assert.ok(Math.abs(fourHour.coords[1].x - raw.coords[0].x) < 0.001);
  assert.ok(fourHour.coords[1].x < 820 - 24);
  assert.equal(raw.coords[1].x, 820 - 24);
  assert.equal(raw.endMs, endMs, "coverage still reports actual raw timestamps");
});
