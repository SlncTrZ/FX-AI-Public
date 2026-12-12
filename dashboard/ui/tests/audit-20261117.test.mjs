import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';
import {buildEquityDetailChart, normalizeRawSnapshots} from '../src/equity-detail.ts';
import {equityOverlayTimeBounds} from '../src/equity-4h.ts';
import * as strategyPresentation from '../src/strategy-presentation.ts';
const transformSync=(source)=>({code:ts.transpileModule(source,{compilerOptions:{jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText});
const text=n=>n==null?'':Array.isArray(n)?n.map(text).join(''):typeof n==='object'?text(n.children):String(n);
function load(file, states=[], extra='') {
 let index=0;
 const React={lazy:()=>()=>null,createElement:(type,props,...children)=>({type,props,children}),useState:v=>[index<states.length?states[index++]:v,()=>{}],useRef:v=>({current:v}),useEffect:()=>{},useMemo:f=>f(),useCallback:f=>f};
 const module={exports:{}};
 vm.runInNewContext(transformSync(fs.readFileSync(new URL('../src/'+file,import.meta.url),'utf8')+extra,{loader:'tsx',format:'cjs'}).code,{React,module,exports:module.exports,require:name=>name==='react'?{...React,default:React}:name==='lucide-react'?new Proxy({},{get:(_,k)=>k}):name.includes('strategy-presentation')?strategyPresentation:name.includes('equity-4h')?{buildEquity4hChart:()=>({coords:[],yTicks:[],areaPaths:[],axisStart:null,minY:0,maxY:1}),equityOverlayTimeBounds,formatUtcBucket:()=>''}:name.includes('equity-detail')?{buildEquityDetailChart,normalizeRawSnapshots}:name.includes('instance-truth')?{deriveInstanceTruth:s=>({assets:['EURUSD'],decisionTimeframe:'M5',desiredMode:'shadow',parametersFingerprint:'fp'}),formatAckStatusLabel:()=>''}:name.includes('dialog-focus')?{useDialogFocus:()=>({current:null})}:name.includes('control-state')?{resolveEntryControlState:()=>({})}:name.includes('update-operation')?{describeLastReceipt:()=>null,describeUpdateOperation:()=>'',expireUpdateOperation:o=>o,resolveUpdateOperation:o=>o,startUpdateOperation:()=>({})}:{},window:{},performance:{now:()=>0}});
 return module.exports;
}
for(const currency of ['USC','EUR','JPY',null])test('reset native units '+currency,()=>{
 const {ConfigDialog}=load('LiveCockpit.tsx',[], '\nexport {ConfigDialog};');
 const tree=ConfigDialog({initialTab:'reset',status:{account:{identity:{login:1,server:'fixture',currency},financials:{balance:1234,equity:1235,base_v0:1200}}},config:{},onClose:()=>{}});
 const rendered=text(tree);
 assert.ok(rendered.includes(currency?'1,234.00 '+currency:'—'));
 assert.doesNotMatch(rendered,/\$1,234/); if(!currency)assert.doesNotMatch(rendered,/\(USC\)/);
 assert.match(rendered,/UTC DAY.*UTC midnight/);
 assert.doesNotMatch(rendered,/Bắt đầu tính lại PnL ngày/);
});
test('unavailable ledger cannot render financial zero or empty-history claim',()=>{
 const {EquityCurveAndTrades}=load('EquityCurveAndTrades.tsx',[{trades:[],trade_history:{state:'UNAVAILABLE'},sampled_points:[]}]);
 const rendered=text(EquityCurveAndTrades({currency:'EUR'}));
  assert.match(rendered,/Chưa có lịch sử giao dịch đã xác minh/);
 assert.doesNotMatch(rendered,/\+0\.0 EUR|0 W \/ 0 L|0 trades|Chưa có lệnh nào/);
});
test('custom instances receive explicitly type-level ranking, not invented instance stats',()=>{
 const ranking={source:'forex_ai_strategy_ranking',aggregation_scope:'STRATEGY_TYPE',currency:'EUR',strategies:[{strategy_id:'ema_ribbon_rsi',rank:1,net_pnl:12,shadow_wr:60,shadow_orders:5}]};
 const state={strategies:[{id:'custom_a',strategy_type:'ema_ribbon_rsi'},{id:'custom_b',strategy_type:'ema_ribbon_rsi'}]};
 const {StrategyControls}=load('StrategyControls.tsx',[new Set(),ranking,'',false,state,'',null]);
 const rendered=text(StrategyControls({config:{effects:{},layout:{}},owner:false,pollMs:1000}));
 assert.equal((rendered.match(/TYPE AGGREGATE/g)||[]).length,2);
 assert.equal((rendered.match(/PnL \+12\.00 EUR/g)||[]).length,2);
});
test('ARM confirmation submits the revision observed during review',()=>{
 const source=fs.readFileSync(new URL('../src/LiveCockpit.tsx',import.meta.url),'utf8');
 assert.match(source,/fetchData.*\/api\/strategies/);
 assert.match(source,/revision:.*revision/);
});
