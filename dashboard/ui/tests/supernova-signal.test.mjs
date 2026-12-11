import assert from 'node:assert/strict';
import {test} from 'node:test';
import {isHighConfidenceNova} from '../src/supernova-signal.ts';
import {createMeteorEngine} from '../src/meteor-engine.js';

test('history glow needs typed five of five and strictly over80%, never a NEWS score',()=>{
 const good={kind:'signal',passed:5,total:5,confidence:.81};assert.equal(isHighConfidenceNova(good),true);
 for(const change of [{confidence:.8},{confidence:NaN},{confidence:1.1},{passed:4},{total:6},{kind:'news'},{passed:undefined}])assert.equal(isHighConfidenceNova({...good,...change}),false);
});
test('boost ignites at a real10–20% of full ray distance, without prefilled progress',()=>{
 for(const threshold of [.1,.15,.2]){
  let count=0;const engine=createMeteorEngine(()=>count++,0);engine.resize(1000,600);
  const sky=engine.createSky();engine.resetEarly(sky);
  const meteor=engine.createBoost(0,'test',sky,threshold);
  assert.equal(meteor.distanceTraveled,0);assert.equal(meteor.hasBoosted,false);
  let steps=0;while(!meteor.hasBoosted&&steps++<1000)engine.updateBoost(meteor,'test');
  assert.equal(count,1);const progress=meteor.distanceTraveled/meteor.totalJourney;
  assert.ok(progress>=threshold&&progress<=threshold+.01,`${progress} at ${threshold}`);
  assert.ok(meteor.x>=0&&meteor.x<1000&&meteor.y>=0&&meteor.y<600);
  assert.ok(engine.effectAlpha('test')>0);
  for(let i=0;i<1000;i++)engine.tickEffects();
  assert.equal(engine.effectAlpha('test'),0);
 }
});
