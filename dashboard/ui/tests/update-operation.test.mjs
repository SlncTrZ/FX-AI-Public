import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import ts from "typescript";

const source = fs.readFileSync(new URL("../src/update-operation.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
}).outputText;
const {
  OBSERVED_AT_TOLERANCE_MS,
  UPDATE_OBSERVATION_WINDOW_MS,
  describeLastReceipt,
  describeUpdateOperation,
  expireUpdateOperation,
  resolveUpdateOperation,
  startUpdateOperation,
} = await import("data:text/javascript;base64," + Buffer.from(compiled).toString("base64"));

const T0 = "2026-12-12T10:00:00.000Z";
const T0_MS = Date.parse(T0);
const WINDOW = UPDATE_OBSERVATION_WINDOW_MS;
const started = {
  status: "UPDATE_STARTED",
  target_tag: "v1.2.3",
  active_tag: "v1.2.2",
  started_after_utc: T0,
  observed_at: new Date(T0_MS + 60_000).toISOString(),
};

test("started_after_utc is the anchor even when observed_at is later", () => {
  const op = startUpdateOperation(started, T0_MS + 120_000);
  assert.equal(op.phase, "running");
  assert.equal(op.anchor, T0);
  assert.equal(op.anchor_source, "started_after_utc");
  assert.equal(op.deadline_after_utc, new Date(T0_MS + WINDOW).toISOString());
});

test("older backend falls back to observed_at with a race tolerance", () => {
  const observed = new Date(T0_MS + 5_000).toISOString();
  const op = startUpdateOperation({ ...started, started_after_utc: undefined, observed_at: observed }, T0_MS + 5_000);
  assert.equal(op.anchor_source, "observed_at_fallback");
  assert.equal(op.detail, "ANCHOR_OBSERVED_AT_FALLBACK");
  assert.equal(op.deadline_after_utc, new Date(T0_MS + 5_000 - OBSERVED_AT_TOLERANCE_MS + WINDOW).toISOString());
  // A receipt very slightly predating observed_at is still accepted inside tolerance.
  const nearRace = resolveUpdateOperation(op, {
    last_receipt: { status: "UPDATED", tag: "v1.2.3", recorded_at_utc: new Date(T0_MS + 2_000).toISOString() },
  }, T0_MS + 10_000);
  assert.equal(nearRace.phase, "updated");
});

test("previous receipt never becomes this click's result; polling stays bounded", () => {
  const op = startUpdateOperation(started, T0_MS);
  const oldReceipt = {
    updating_now: false,
    active_tag: "v1.2.2",
    last_receipt: { status: "UPDATED", tag: "v1.2.1", recorded_at_utc: "2026-12-11T09:00:00.000Z" },
  };
  const early = resolveUpdateOperation(op, oldReceipt, T0_MS + 2_500);
  assert.equal(early.phase, "running");
  assert.equal(early.detail, "STALE_RECEIPT_IGNORED");
  assert.equal(describeUpdateOperation(early), "Đã gửi yêu cầu cập nhật; đang chờ updater xác nhận (không dùng receipt cũ).");

  const afterWindow = resolveUpdateOperation(op, oldReceipt, T0_MS + WINDOW + 1);
  assert.equal(afterWindow.phase, "unverified");
  assert.equal(afterWindow.detail, "STALE_RECEIPT_IGNORED");
  assert.notEqual(describeUpdateOperation(afterWindow), describeUpdateOperation(early));
});

test("updating_now=true is bounded and cannot poll forever", () => {
  const op = startUpdateOperation(started, T0_MS);
  const active = { updating_now: true, active_tag: "v1.2.2", last_receipt: null };
  const within = resolveUpdateOperation(op, active, T0_MS + WINDOW - 1);
  assert.equal(within.phase, "running");
  const expired = resolveUpdateOperation(op, active, T0_MS + WINDOW + 1);
  assert.equal(expired.phase, "unverified");
  assert.equal(expired.detail, "OBSERVATION_WINDOW_EXPIRED");
});

test("repeated transport failures expire at the deadline", () => {
  const op = startUpdateOperation(started, T0_MS);
  assert.equal(expireUpdateOperation(op, T0_MS + WINDOW - 1).phase, "running");
  const expired = expireUpdateOperation(op, T0_MS + WINDOW + 1);
  assert.equal(expired.phase, "unverified");
  assert.equal(expired.detail, "OBSERVATION_WINDOW_EXPIRED");
});

test("only ordered, matching evidence resolves the operation", () => {
  const op = startUpdateOperation(started, T0_MS);
  const ordered = new Date(T0_MS + 30_000).toISOString();
  assert.equal(resolveUpdateOperation(op, {
    active_tag: "v1.2.2",
    last_receipt: { status: "UPDATED", release_id: "v1.2.3:abc123", recorded_at_utc: ordered },
  }, T0_MS + 31_000).phase, "updated");
  assert.equal(resolveUpdateOperation(op, {
    active_tag: "v1.2.2",
    last_receipt: { status: "NO_NEW_RELEASE", tag: "v1.2.3", recorded_at_utc: ordered },
  }, T0_MS + 31_000).phase, "up_to_date");
  assert.equal(resolveUpdateOperation(op, {
    active_tag: "v1.2.2",
    last_receipt: { status: "FAILED", reason: "VERIFY_FAILED", recorded_at_utc: ordered },
  }, T0_MS + 31_000).phase, "failed");
  const mismatched = resolveUpdateOperation(op, {
    active_tag: "v1.2.2",
    last_receipt: { status: "UPDATED", tag: "v9.9.9", recorded_at_utc: ordered },
  }, T0_MS + 31_000);
  assert.equal(mismatched.phase, "running");
  assert.equal(mismatched.detail, "RECEIPT_TAG_MISMATCH");
});

test("active tag equal to the target is direct evidence without a receipt", () => {
  const op = startUpdateOperation(started, T0_MS);
  const resolved = resolveUpdateOperation(op, { updating_now: false, active_tag: "v1.2.3", last_receipt: null }, T0_MS + 5_000);
  assert.deepEqual([resolved.phase, resolved.detail], ["updated", "ACTIVE_TAG"]);
});

test("UP_TO_DATE start is terminal up_to_date and historical receipt is labelled history", () => {
  const op = startUpdateOperation({ status: "UP_TO_DATE", latest_tag: "v1.2.3", active_tag: "v1.2.3" }, T0_MS);
  assert.equal(op.phase, "up_to_date");
  assert.equal(resolveUpdateOperation(op, { updating_now: true }, T0_MS + WINDOW * 2).phase, "up_to_date");
  const label = describeLastReceipt({ status: "UPDATED", release_id: "v1.2.2:sha", recorded_at_utc: T0 });
  assert.match(label, /^Lần chạy gần nhất: UPDATED · v1\.2\.2:sha/);
  assert.equal(describeLastReceipt(null), null);
});
