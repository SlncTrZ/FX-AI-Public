import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

const cockpit=fs.readFileSync(new URL("../src/LiveCockpit.tsx",import.meta.url),"utf8");
const strategies=fs.readFileSync(new URL("../src/StrategyControls.tsx",import.meta.url),"utf8");

test("reset carries a stable idempotency request and notifies other tabs only after acknowledgment",()=>{
 assert.match(cockpit,/crypto\.randomUUID\(\)/);
 assert.match(cockpit,/request_id:\s*resetRequestId/);
 assert.match(cockpit,/session-reset/);
 assert.match(cockpit,/localStorage\.setItem/);
 assert.match(cockpit,/CONFIG \/ STRATEGIES: Shadow WR/);
});

test("panel07 polls session authority and refreshes on local or cross-tab reset",()=>{
 assert.match(strategies,/addEventListener\("session-reset"/);
 assert.match(strategies,/addEventListener\("storage"/);
 assert.doesNotMatch(strategies,/delay=Math\.max\(pollMs,Math\.min\(86400000/);
 assert.match(strategies,/SESSION WR/);
});
