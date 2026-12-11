import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

test('tick stream binds the dashboard symbol universe and three trace colors', () => {
  const source = readFileSync(new URL('../src/LiveCockpit.tsx', import.meta.url), 'utf8');
  assert.doesNotMatch(source, /<small>ACCOUNT \/ CONTROL TRUTH<\/small>/, 'Old truth card title must be replaced');
  assert.match(source, /function TickStreamChart/, 'TickStreamChart component must be defined');
  assert.match(source, /<TickStreamChart/, 'TickStreamChart must be rendered inside finance section');
  assert.match(source, /#ffd700/, 'Gold color must be used for XAUUSD');
  assert.match(source, /#00f2fe/, 'Neon cyan/blue color must be used for BTCUSD');
  assert.match(source, /lc-tick-chart-card/, 'Card must have tick chart styling');
  assert.match(source, /EURUSD:"#8de4a9"/);
  assert.match(source, /data-tick-series=\{symbol\}/);
  assert.doesNotMatch(source, /<b>XAUUSD<\/b>\s*<strong>/, 'Dual tick pills must not display prices');
});
