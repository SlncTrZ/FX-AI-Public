import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import ts from "typescript";

const source = fs.readFileSync(new URL("../src/control-state.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
}).outputText;
const { resolveEntryControlState } = await import("data:text/javascript;base64," + Buffer.from(compiled).toString("base64"));

const liveControl = {
  armed: true,
  kill_switch: false,
  maintenance: false,
  execution_enabled: true,
  entries_allowed_by_control: true,
  reason: "OPERATOR_ARM",
  expiry: null,
};
const ready = { permission_ready: true, reasons: [] };

test("persisted ARM with ready gates and execution on allows entries", () => {
  const truth = resolveEntryControlState({ connected: true, control: liveControl, readiness: ready });
  assert.equal(truth.state, "ARMED");
  assert.equal(truth.canOpenOrders, true);
});

test("missing armed boolean is unknown, not DISARMED", () => {
  for (const armed of [undefined, null, "true", 1]) {
    const truth = resolveEntryControlState({ connected: true, control: { ...liveControl, armed }, readiness: ready });
    assert.equal(truth.state, "UNKNOWN", `armed=${String(armed)}`);
    assert.equal(truth.canOpenOrders, false);
  }
});

test("explicit maintenance boolean wins even when reason is an operator reason", () => {
  const truth = resolveEntryControlState({
    connected: true,
    control: { ...liveControl, maintenance: true, entries_allowed_by_control: false, reason: "OPERATOR_EMERGENCY_STOP" },
    readiness: ready,
  });
  assert.equal(truth.state, "MAINTENANCE");
  assert.equal(truth.blockCode, "MAINTENANCE_MODE");
});

test("legacy reason MAINTENANCE_MODE still reports maintenance", () => {
  const control = { armed: false, kill_switch: false, execution_enabled: true, entries_allowed_by_control: false, reason: "MAINTENANCE_MODE" };
  assert.equal(resolveEntryControlState({ connected: true, control, readiness: ready }).state, "MAINTENANCE");
});

test("ARMED with entries allowed but execution switch off is blocked as EXECUTION OFF", () => {
  // /api/status computes entries_allowed_by_control from arm/kill/maintenance/expiry only;
  // execution_enabled is reported separately, so the UI must not collapse it into ARMED.
  const truth = resolveEntryControlState({
    connected: true,
    control: { ...liveControl, execution_enabled: false },
    readiness: ready,
  });
  assert.equal(truth.state, "ARMED_BLOCKED");
  assert.equal(truth.canOpenOrders, false);
  assert.equal(truth.label, "ARMED · EXECUTION OFF");
  assert.equal(truth.blockCode, "EXECUTION_DISABLED");
});

test("missing execution switch fact stays unverified instead of claiming ON or OFF", () => {
  const truth = resolveEntryControlState({ connected: true, control: { ...liveControl, execution_enabled: undefined }, readiness: ready });
  assert.equal(truth.state, "ARMED_UNVERIFIED");
  assert.equal(truth.blockCode, "EXECUTION_ENABLED_UNKNOWN");
});

test("kill, disarmed and blocked readiness keep independent truths", () => {
  const kill = resolveEntryControlState({ connected: true, control: { ...liveControl, kill_switch: true }, readiness: ready });
  assert.deepEqual([kill.state, kill.blockCode], ["KILL", "KILL_SWITCH_ACTIVE"]);
  const disarmed = resolveEntryControlState({ connected: true, control: { ...liveControl, armed: false }, readiness: ready });
  assert.deepEqual([disarmed.state, disarmed.blockCode], ["DISARMED", null]);
  const blocked = resolveEntryControlState({
    connected: true,
    control: { ...liveControl, entries_allowed_by_control: false, expiry: "2026-12-12T10:00:00Z" },
    readiness: ready,
  });
  assert.equal(blocked.state, "ARMED_BLOCKED");
  const gates = resolveEntryControlState({
    connected: true,
    control: liveControl,
    readiness: { permission_ready: false, reasons: ["BROKER_EQUITY_STALE"] },
  });
  assert.deepEqual([gates.state, gates.blockCode], ["ARMED_BLOCKED", "BROKER_EQUITY_STALE"]);
  const unverified = resolveEntryControlState({ connected: true, control: liveControl, readiness: null });
  assert.equal(unverified.state, "ARMED_UNVERIFIED");
  const offline = resolveEntryControlState({ connected: false, control: liveControl, readiness: ready });
  assert.equal(offline.state, "UNKNOWN");
});
