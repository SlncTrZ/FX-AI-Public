import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';
import {buildEquityDetailChart, normalizeRawSnapshots} from '../src/equity-detail.ts';
import {equityOverlayTimeBounds} from '../src/equity-4h.ts';

// Execute the real TSX with deterministic hooks; no browser, socket or server.
for (const missing of [false, true]) test(`closed exit-deal net truth (missing=${missing})`, () => {
  const source = fs.readFileSync(new URL('../src/EquityCurveAndTrades.tsx', import.meta.url), 'utf8');
  const data = {trade_history:{state:'AVAILABLE'},trades: [{ticket: 1, symbol: 'EURUSD', side: 'BUY', volume: 1,
    price_open: 1, price_close: 2, profit: 5, commission: -2, swap: -1, fee: -1,
    entry_cost_allocation: -3, net_profit: -2}], sampled_points: []};
  if (missing) data.trades[0].net_profit = null;
  let state = 0;
  const React = {createElement: (type, props, ...children) => ({type, props, children}),
    useState: initial => [state++ === 0 ? data : initial, () => {}],
    useEffect: () => {}, useMemo: fn => fn(), useCallback: fn => fn};
  const module = {exports: {}};
  vm.runInNewContext(ts.transpileModule(source, {compilerOptions: {
    jsx: ts.JsxEmit.React, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
  }}).outputText, {
    module, exports: module.exports, require: name => name === 'react' ? {...React, default: React} :
      name === 'lucide-react' ? new Proxy({}, {get: (_, key) => key}) :
      name.includes('equity-detail') ? {buildEquityDetailChart, normalizeRawSnapshots} :
      {buildEquity4hChart: () => ({coords:[], yTicks:[], missingCount:0, areaPaths:[], axisStart:null, minY:0, maxY:1}), equityOverlayTimeBounds, formatUtcBucket: () => ''},
  });
  const tree = module.exports.EquityCurveAndTrades({currency:'USD'});
  const text = node => node == null ? '' : Array.isArray(node) ? node.map(text).join('') :
    typeof node === 'object' ? text(node.children) : String(node);
  const rendered = text(tree);
  if (missing) {
    assert.match(rendered, /Lịch sử lãi lỗ ròng chưa đầy đủ/);
    assert.ok(!rendered.includes("+5.0"));
    return;
  }
  assert.match(rendered, /-2\.0 USD/);
  assert.match(rendered, /0 W \/ 1 L/);
  assert.match(rendered, /WIN RATE \(EXIT DEALS\)/);
  assert.match(rendered, /NET PnL \(USD\)/);
  assert.ok(JSON.stringify(tree).includes('row-loss'));
});
