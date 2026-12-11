import test from 'node:test';
import assert from 'node:assert/strict';
import {tickContinuous,snapshotReceipt} from '../src/tick-continuity.ts';
test('UI tolerates short gaps and only becomes stale after ten seconds of silence',()=>{
 for(const elapsed of [0,1000,5000,9999])assert.equal(tickContinuous(100,100+elapsed),true);
 assert.equal(tickContinuous(100,10100),false);
 assert.equal(tickContinuous(10101,10101),true);
 assert.equal(tickContinuous(undefined,100),false);
});
test('snapshot age is calculated on the server clock, not the client or broker clock',()=>{
 assert.equal(snapshotReceipt(1_000_000,1_005_000,500),-4500);
 assert.equal(tickContinuous(snapshotReceipt(1_000_000,1_005_000,500),500),true);
 assert.equal(tickContinuous(snapshotReceipt(1_000_000,1_020_000,500),500),false);
 assert.equal(snapshotReceipt(100,NaN,500),undefined);
});
