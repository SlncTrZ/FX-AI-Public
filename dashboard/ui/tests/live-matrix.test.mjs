import assert from "node:assert/strict";
import {test} from "node:test";
import {matrixCells,colorDelta,VIOLET} from "../src/live-matrix.ts";
const quotes=Array.from({length:20},(_,id)=>({id,symbol:"BTCUSDm",bid:100,ask:101,broker_time_ms:id*100,received_ms:id*100,age_at_receive_ms:0,type:"tick",spread:1}));
test("unchanged measured tick features stay at the balance color",()=>{
 const cells=matrixCells(quotes,8);
 assert.equal(cells.length,14);
 assert.ok(cells.every(c=>c.color===VIOLET[2]));
});
test("increasing and decreasing deltas use the owner five-step palette",()=>{
 assert.equal(colorDelta(2,1,1),"#eac6ff");
 assert.equal(colorDelta(1.1,1,1),"#db9dff");
 assert.equal(colorDelta(1,1,1),"#ce7aff");
 assert.equal(colorDelta(.9,1,1),"#b83dff");
 assert.equal(colorDelta(0,1,1),"#a200ff");
});
test("a real new broker price changes the matrix while missing data stays unknown",()=>{
 const moved=[...quotes,{...quotes.at(-1),id:21,bid:102,ask:103}];
 assert.equal(matrixCells(moved,8)[0].color,"#eac6ff");
 assert.ok(matrixCells([],8).every(c=>c.value===null&&c.color==="#21102c"));
 assert.equal(quotes.at(-1).bid,100);
});
