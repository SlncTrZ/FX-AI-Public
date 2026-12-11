import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";

const cockpit=readFileSync(new URL("../src/LiveCockpit.tsx",import.meta.url),"utf8");
const workflow=readFileSync(new URL("../src/ExecutionWorkflow.tsx",import.meta.url),"utf8");

test("header distinguishes broker telemetry lag from broker position safety",()=>{
  for(const label of ["BROKER DATA STALE","RISK BLOCKED","SYSTEM DEGRADED","SYSTEM ONLINE","STATUS UNKNOWN"]){
    assert.ok(cockpit.includes(label), label);
  }
  assert.match(cockpit,/BROKER_EQUITY_STALE/);
  assert.match(cockpit,/UNPROTECTED_POSITION/);
  assert.match(cockpit,/UNRESOLVED_EXECUTION_INTENTS/);
  assert.match(cockpit,/healthReasons\.join/);
});
test("workflow stage cards keep only canonical labels",()=>{
  assert.match(workflow,/const labels=\["START","FRESH RISK","BROKER CHECK","AI ADVISORY","EXECUTE"\]/);
  assert.doesNotMatch(workflow,/lc-ai-confidence/);
  assert.match(workflow,/data-send-observed=\{String\(Boolean\(projection\?\.send_observed\)\)\}/);
});
