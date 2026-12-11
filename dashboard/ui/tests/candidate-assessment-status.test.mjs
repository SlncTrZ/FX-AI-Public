import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

test('candidate history distinguishes pending, unavailable and not assessed without inventing scores',()=>{
 const source=readFileSync(new URL('../src/ExecutionWorkflow.tsx',import.meta.url),'utf8');
 assert.match(source,/assessment_status/);
 assert.match(source,/PENDING/);
 assert.match(source,/UNAVAILABLE/);
 assert.match(source,/NOT_ASSESSED/);
 assert.match(source,/available&&completed\(point\)&&unit\(point\?\.confidence\)/);
 assert.doesNotMatch(source,/method:\s*["']POST/);
});
