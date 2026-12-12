import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import ts from "typescript";

const source = fs.readFileSync(new URL("../src/switch-operation.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 },
}).outputText;
const {
  beginSwitchOperation,
  completeSwitchOperation,
  isSwitchSuccessStatus,
  normalizeSwitchMapping,
  readPendingSwitch,
} = await import("data:text/javascript;base64," + Buffer.from(compiled).toString("base64"));

const fingerprint = "a".repeat(64);
const destination = { fingerprint, symbol_mapping: { XAUUSD: "XAUUSDm", EURUSD: "EURUSDm" } };
const storage = () => {
  const map = new Map();
  return { getItem: key => map.get(key) ?? null, setItem: (key, value) => map.set(key, value), removeItem: key => map.delete(key) };
};
const uuid = () => "switch-request-0001";

test("reopening or remounting replays the same request id", () => {
  const store = storage();
  const first = beginSwitchOperation(store, destination, uuid);
  assert.equal(first.request_id, uuid());
  assert.deepEqual(beginSwitchOperation(store, destination, () => "another-id-0001"), first);
  assert.deepEqual(readPendingSwitch(store, fingerprint), first);
});

test("mapping identity is order-insensitive and trimmed", () => {
  const store = storage();
  const first = beginSwitchOperation(store, { fingerprint, symbol_mapping: { " XAUUSD ": " XAUUSDm ", EURUSD: "EURUSDm" } }, uuid);
  const reordered = beginSwitchOperation(store, { fingerprint, symbol_mapping: { EURUSD: "EURUSDm", XAUUSD: "XAUUSDm" } }, uuid);
  assert.equal(reordered.request_id, first.request_id);
  assert.deepEqual(reordered.symbol_mapping, { EURUSD: "EURUSDm", XAUUSD: "XAUUSDm" });
});

test("a changed mapping for the same account is blocked, never silently applied", () => {
  const store = storage();
  const first = beginSwitchOperation(store, destination, uuid);
  assert.throws(
    () => beginSwitchOperation(store, { fingerprint, symbol_mapping: { XAUUSD: "GOLD" } }, () => "new-request-0001"),
    /SWITCH_OPERATION_DESTINATION_CHANGED/,
  );
  assert.deepEqual(readPendingSwitch(store, fingerprint), first);
});

test("only the matching acknowledged fingerprint and success status clear the request", () => {
  for (const ack of [
    { fingerprint: "b".repeat(64), status: "ACCOUNT_SWITCHED" },
    { fingerprint: "", status: "ACCOUNT_SWITCHED" },
    { fingerprint, status: "ACCOUNT_SWITCHED_PARTIAL_RESTORE_PENDING" },
    { fingerprint, status: "ACCOUNT_SWITCH_FAILED" },
  ]) {
    const store = storage();
    const pending = beginSwitchOperation(store, destination, uuid);
    assert.throws(() => completeSwitchOperation(store, destination, pending.request_id, ack));
    assert.deepEqual(readPendingSwitch(store, fingerprint), pending);
  }
  const store = storage();
  const pending = beginSwitchOperation(store, destination, uuid);
  completeSwitchOperation(store, destination, pending.request_id, { fingerprint, status: "ACCOUNT_SWITCHED_PARTIAL_RESTORE" });
  assert.equal(readPendingSwitch(store, fingerprint), null);
});

test("a stale request id cannot clear a newer unresolved request", () => {
  const store = storage();
  const pending = beginSwitchOperation(store, destination, uuid);
  completeSwitchOperation(store, destination, "switch-request-9999", { fingerprint, status: "ACCOUNT_SWITCHED" });
  assert.deepEqual(readPendingSwitch(store, fingerprint), pending);
});

test("invalid destination, corrupt storage or bad request id fail closed before sending", () => {
  assert.throws(() => beginSwitchOperation(storage(), { fingerprint: "short" }, uuid), /FINGERPRINT_INVALID/);
  assert.throws(() => beginSwitchOperation(storage(), { fingerprint, symbol_mapping: { XAUUSD: "" } }, uuid), /MAPPING_INVALID/);
  assert.throws(() => beginSwitchOperation({ getItem: () => "not-json" }, destination, uuid), /STORAGE_INVALID/);
  assert.throws(() => beginSwitchOperation(storage(), destination, () => "bad id"), /REQUEST_ID_INVALID/);
  assert.throws(() => readPendingSwitch(storage(), "nope"), /FINGERPRINT_INVALID/);
});

test("status helper accepts exactly the two switched statuses", () => {
  assert.equal(isSwitchSuccessStatus("ACCOUNT_SWITCHED"), true);
  assert.equal(isSwitchSuccessStatus("ACCOUNT_SWITCHED_PARTIAL_RESTORE"), true);
  assert.equal(isSwitchSuccessStatus("ACCOUNT_SWITCHED_PARTIAL_RESTORE_PENDING"), false);
  assert.equal(isSwitchSuccessStatus("ACCOUNT_SWITCH_FAILED"), false);
  assert.deepEqual(normalizeSwitchMapping(undefined), {});
});
