import test from "node:test";
import assert from "node:assert/strict";
import {buildEquity4hChart, normalizeObservedSamples, formatUtcBucket, FOUR_HOURS_MS} from "../src/equity-4h.ts";

const layout = {width: 820, height: 220, padL: 68, padR: 24, padT: 18, padB: 34, baseV0: 1000};
const p = (hour, equity, balance, day = 13) => ({
  bucket_start_utc: `2026-11-${String(day).padStart(2, "0")}T${String(hour).padStart(2, "0")}:00:00Z`,
  captured_at_utc: `2026-11-${String(day).padStart(2, "0")}T${String(hour).padStart(2, "0")}:02:00Z`,
  equity, balance, currency: "USC", status: "OBSERVED",
});

test("Equity moves on a 4h broker observation even with no closed deals", () => {
  const chart = buildEquity4hChart([p(0, 1000, 1000), p(4, 1015, 1000), p(8, 1028, 1018)], [], layout);
  assert.equal(chart.coords.length, 3);
  assert.equal(chart.pathEquity.match(/L /g)?.length, 2);
  assert.equal(chart.coords[0].yB, chart.coords[1].yB);
  assert.notEqual(chart.coords[0].yE, chart.coords[1].yE);
  assert.equal(chart.areaPaths.length, 1);
  assert.equal(chart.axisEnd - chart.axisStart, 2 * FOUR_HOURS_MS);
});

test("Elapsed UTC time, not point index, controls X; missing buckets break paths", () => {
  const chart = buildEquity4hChart([p(0, 1000, 1000), p(4, 1015, 1000), p(16, 1030, 1018)],
    ["2026-11-13T08:00:00Z", "2026-11-13T12:00:00Z"], layout);
  const [a,b,c] = chart.coords;
  assert.ok(Math.abs((b.x-a.x) / (c.x-a.x) - 0.25) < 0.001);
  assert.equal(chart.pathEquity.split("M ").length - 1, 2);
  assert.equal(chart.pathBalance.split("M ").length - 1, 2);
  assert.equal(chart.areaPaths.length, 1);
  assert.equal(chart.missingCount, 2);
});

test("No fake NOW or BASE V0 points; single actual sample remains a single marker", () => {
  const empty = buildEquity4hChart([], [], layout);
  assert.equal(empty.coords.length, 0);
  assert.equal(empty.pathEquity, "");
  assert.equal(empty.areaPaths.length, 0);
  const single = buildEquity4hChart([p(4, 1000, 1000)], [], layout);
  assert.equal(single.coords.length, 1);
  assert.equal(single.pathBalance.split("M ").length - 1, 1);
  assert.equal(single.pathBalance.includes("L "), false);
});

test("Incorrect timestamps, duplicates and nonfinite amounts never reach geometry", () => {
  const duplicate = p(4, 9999, 9999);
  const pts = normalizeObservedSamples([
    p(8, 1010, 1000), p(4, 1005, 1000), duplicate,
    {...p(12, 1015, 1000), captured_at_utc:"2026-11-13T12:07:00Z"},
    {...p(16, 1015, 1000), equity:Infinity},
    {...p(0, 1000, 1000), bucket_start_utc:"2026-11-13T01:00:00Z"},
    {...p(0, 1000, 1000), captured_at_utc:"2026-11-12T23:59:59Z"},
  ]);
  assert.deepEqual(pts.map(x => x.bucket_start_utc), ["2026-11-13T04:00:00Z","2026-11-13T08:00:00Z"]);
  assert.equal(pts[0].equity, 1005);
  assert.equal(formatUtcBucket("2026-11-13T08:00:00Z"), "13/11 08:00 UTC");
});

test("Trailing missing periods expand the time axis without forging values", () => {
  const chart = buildEquity4hChart([p(0, 1000, 1000), p(4, 1000, 1000)],
    ["2026-11-13T08:00:00Z", "2026-11-13T12:00:00Z"], layout);
  assert.equal(chart.axisEnd - chart.axisStart, 12 * 3600000);
  assert.equal(chart.coords.length, 2);
  assert.ok(chart.coords.at(-1).x < 68 + (820 - 68 - 24) / 2);
});

test("4h series shares the real UTC axis with newer raw snapshots without inventing 4h points", () => {
  const startMs = Date.parse("2026-11-13T00:00:00Z");
  const endMs = Date.parse("2026-11-13T05:00:00Z");
  const chart = buildEquity4hChart([p(0, 1000, 1000), p(4, 1015, 1000)], [],
    {...layout, timeBounds:{startMs, endMs}});
  assert.equal(chart.axisStart, startMs);
  assert.equal(chart.axisEnd, endMs);
  assert.equal(chart.coords.length, 2);
  assert.ok(Math.abs(chart.coords[1].x - (68 + (4 / 5) * (820 - 68 - 24))) < 0.001);
  assert.ok(chart.coords[1].x < 820 - 24, "the older 4h point must not appear at NOW");
});
