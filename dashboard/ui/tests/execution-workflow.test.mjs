import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
test('workflow reads telemetry only and labels replay without trading calls',()=>{
 const source=readFileSync(new URL('../src/ExecutionWorkflow.tsx',import.meta.url),'utf8');
 assert.match(source,/\/api\/execution-workflow/);
 assert.match(source,/REPLAY/);
 assert.match(source,/send_observed/);
 assert.match(source,/AI ADVISORY/);
 assert.doesNotMatch(source,/method:\s*["']POST/);
 assert.match(source,/clearInterval/);
});
