import assert from "node:assert/strict";
import {test} from "node:test";
import {newestTwo,approachLevel} from "../src/presentation.ts";
import {tickDynamics} from "../src/market-dynamics.ts";
const quote=(id,bid)=>({id,bid,ask:bid+1,broker_time_ms:id*100,received_ms:id*100,symbol:"BTCUSDm",type:"tick",spread:1,age_at_receive_ms:0});
test("two measured ticks produce real gauges; no-data/stale stays unknown",()=>{
 assert.equal(tickDynamics([quote(1,100)],true).bull,null);
 assert.equal(tickDynamics([quote(1,100),quote(2,101)],true).bull,1);
 assert.equal(tickDynamics([quote(1,100),quote(2,100)],true).momentum,0);
 assert.equal(tickDynamics([quote(1,100),quote(2,101)],false).volatility,null);
});
test("the third event replaces the oldest and smoothing moves at most one shade",()=>{
 const events=[{id:"one"},{id:"two"}];
 assert.deepEqual(newestTwo(events,{id:"three"}).map(x=>x.id),["two","three"]);
 for(let current=0;current<5;current++)for(let target=0;target<5;target++)
  assert.ok(Math.abs(approachLevel(current,target)-current)<=1);
});
