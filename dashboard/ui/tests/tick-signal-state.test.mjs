import test from 'node:test';
import assert from 'node:assert/strict';
import {tickDynamics,tickSignalState} from '../src/market-dynamics.ts';
const q=(bid,ask=bid+1)=>({bid,ask});
test('flat fresh market remains measured zero, not stale',()=>{
 const quotes=[q(100),q(100)];
 assert.equal(tickSignalState(quotes,true),'READY');
 assert.deepEqual(tickDynamics(quotes,true),{bull:0,momentum:0,volatility:0});
});
test('signal missingness distinguishes stale, warming and invalid quotes',()=>{
 assert.equal(tickSignalState([q(100),q(101)],false),'STALE');
 assert.equal(tickSignalState([],true),'WARMING_UP');
 assert.equal(tickSignalState([q(100)],true),'WARMING_UP');
 assert.equal(tickSignalState([q(NaN),q(100)],true),'INVALID_QUOTES');
 assert.equal(tickDynamics([q(100),q(101)],false).momentum,null);
});
