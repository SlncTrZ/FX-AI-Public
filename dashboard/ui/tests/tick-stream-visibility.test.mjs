import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';
import {sourceTickFresh,twoLayerTickLive,tickLiveWithHistory} from '../src/tick-continuity.ts';

test('two-layer tick liveness separates transport continuity from server-measured source freshness',()=>{
 assert.equal(sourceTickFresh(350,1793941289000),true);
 assert.equal(sourceTickFresh(16000,1793941289000),false);
 assert.equal(sourceTickFresh(null,1793941289000),false);
 assert.equal(twoLayerTickLive(1000,5000,250,1793941289000),true);
 assert.equal(twoLayerTickLive(1000,12000,250,1793941289000),false);
 assert.equal(twoLayerTickLive(1000,5000,16500,1793941289000),false);
});

test('broker tick-history read error suppresses the live indicator without dropping the last quote',()=>{
 assert.equal(tickLiveWithHistory(true,undefined),true);
 assert.equal(tickLiveWithHistory(true,'UPDATED'),true);
 assert.equal(tickLiveWithHistory(true,'NO_NEW_TICKS'),true);
 assert.equal(tickLiveWithHistory(true,'READ_ERROR'),false);
 assert.equal(tickLiveWithHistory(false,'UPDATED'),false);
});

test('actual cockpit tick effect flushes hidden and resumed tabs without waiting for animation frames',()=>{
 const source=readFileSync(new URL('../src/LiveCockpit.tsx',import.meta.url),'utf8');
 const start=source.indexOf('  const s=new EventSource("/api/stream/ticks");');
 const end=source.indexOf('\n },[]);',start);
 assert.ok(start>0&&end>start);
 const body=ts.transpile(source.slice(start,end),{target:ts.ScriptTarget.ES2022});
 let handlers={},visibility={},watch={},queued,stream;
 const document={hidden:false,addEventListener:(k,f)=>visibility[k]=f,removeEventListener:()=>{}};
 const context={document,Map,Date,Math,performance:{now:()=>1000},seq:{current:{}},streamEpoch:{current:null},watchSymbols:['XAUUSD'],canonicalSymbol:s=>s,
  watchSlotForSymbol:s=>s,tickReceipts:{current:{}},snapshotReceipt:()=>0,
  setWatch:f=>watch=typeof f==='function'?f(watch):f,setLatency:()=>{},setStream:()=>{},setTickHistory:()=>{},
  EventSource:class{constructor(){stream=this}addEventListener(k,f){handlers[k]=f}close(){}},
  requestAnimationFrame:f=>{queued=f;return 1},cancelAnimationFrame:()=>{queued=null}};
 const cleanup=vm.runInNewContext('(function(){'+body+'})()',context);
 const tick=id=>handlers.tick({data:JSON.stringify({id,symbol:'XAUUSD',broker_time_ms:Date.now(),received_ms:Date.now(),bid:100+id,ask:101+id})});
 tick(1);assert.equal(watch.XAUUSD,undefined);
 document.hidden=true;tick(2);assert.equal(watch.XAUUSD.quote.id,2);assert.equal(queued,null);
 document.hidden=false;tick(3);visibility.visibilitychange();assert.equal(watch.XAUUSD.quote.id,3);
 document.hidden=true;
 handlers.snapshot({data:JSON.stringify({stream_epoch:'new',stream_state:'CONNECTED',history:[{type:'tick',id:1,symbol:'XAUUSD',broker_time_ms:Date.now(),received_ms:Date.now(),bid:100,ask:101}]})});
 assert.equal(watch.XAUUSD.history.length,1);
 assert.equal(watch.XAUUSD.quote.id,1);
 assert.equal(context.tickReceipts.current.XAUUSD,0);
 handlers.snapshot({data:JSON.stringify({stream_epoch:'empty',stream_state:'CONNECTED',history:[]})});
 assert.equal(Object.keys(watch).length,0);
 assert.equal(Object.keys(context.tickReceipts.current).length,0);
 cleanup();assert.doesNotMatch(source,/TICKS STALE/);
});
