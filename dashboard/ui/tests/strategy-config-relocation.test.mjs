import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const cockpit=readFileSync(new URL('../src/LiveCockpit.tsx',import.meta.url),'utf8');
const strategies=readFileSync(new URL('../src/StrategyControls.tsx',import.meta.url),'utf8');
test('strategies are inside configuration, not main workflow slot',()=>{
 assert.match(cockpit,/tab === "strategies"/);
 const main=cockpit.slice(cockpit.indexOf('<main className="lc-main">'));
 assert.doesNotMatch(main.split('</main>')[0],/<StrategyControls/);
 assert.match(cockpit,/owner=\{owner\}/);
});
test('ranking explicitly identifies simulated entries',()=>{
 assert.match(strategies,/SIMULATION/);
 assert.match(strategies,/simulated entries/);
 assert.doesNotMatch(strategies,/"\+\$"/);
});
