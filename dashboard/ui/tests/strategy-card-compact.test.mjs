import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const source = readFileSync(new URL('../src/StrategyControls.tsx', import.meta.url), 'utf8');
const css = readFileSync(new URL('../src/live-cockpit.css', import.meta.url), 'utf8');

test('07 hides mode, ON/OFF and SHADOW PnL while retaining controls and ranking', () => {
  for (const selector of ['lc-strategy-meta', 'lc-strategy-profit', 'lc-rank-summary', 'lc-shadow-mark']) {
    assert.equal(source.includes(selector), false, selector);
    assert.equal(css.includes('.' + selector), false, selector);
  }
  assert.match(source, /lc-strategy-name/);
  assert.match(source, /lc-strategy-switch/);
  assert.match(source, /aria-checked=\{on\}/);
  assert.match(source, /shadow_wr/);
  assert.match(source, /shadow_orders/);
  assert.match(source, /lc-rank-badge/);
  assert.match(source, /lc-strategy-ack/);
  assert.match(source, /ackLate\?"Xác nhận áp dụng đang chậm":"Đang chờ xác nhận áp dụng"/);
  assert.match(source, /onClick=\{\(\)=>void toggle\(s\)\}/);
  assert.doesNotMatch(source, /s\.effective_mode\.toUpperCase\(\)/);
});

test('07 keeps errors and pending warning accessible', () => {
  assert.match(source, /role="status"/);
  assert.match(source, /role="alert"/);
  const notice = readFileSync(new URL('../src/OwnerErrorNotice.tsx', import.meta.url), 'utf8');
  assert.match(source, /rankError&&<OwnerErrorNotice error=\{rankError\.cause\}/);
  assert.match(notice, /role="alert"/);
});
