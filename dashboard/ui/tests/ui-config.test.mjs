import assert from "node:assert/strict";
import {test} from "node:test";
import {readFileSync} from "node:fs";
import {resolve} from "node:path";
import {parseUIConfig,DEFAULT_UI_CONFIG,UI_CONFIG_URL} from "../src/ui-config.ts";

const source=JSON.parse(readFileSync(resolve(import.meta.dirname,"../public/assets/configUI.json"),"utf8"));
const altered=(patch={})=>({...source,...patch});
test("public runtime config is source-of-truth and 100-point meteor default",()=>{
 assert.equal(UI_CONFIG_URL,"/assets/configUI.json");
 assert.deepEqual(parseUIConfig(source),DEFAULT_UI_CONFIG);
 assert.equal(source.reloadMs,2000);
 assert.equal(source.orbital.minStars,100);
 assert.equal(source.orbital.maxStars,100);
 assert.equal(source.orbital.dustRatio,0);
});
test("runtime config validation rejects bad inputs without silently admitting risk settings",()=>{
 for(const invalid of [
  null,[],{...source,version:2},{...source,reloadMs:200},
  altered({orbital:{...source.orbital,minStars:500,maxStars:400}}),
  altered({orbital:{...source.orbital,minStars:200,maxStars:100}}),
  altered({orbital:{...source.orbital,targetFPS:Infinity}}),
  altered({orbital:{...source.orbital,dustRatio:-1}}),
  altered({effects:{...source.effects,enableGlow:"true"}}),
  altered({news:{...source.news,pollMs:500}}),
 ])assert.equal(parseUIConfig(invalid),null);
 const valid=parseUIConfig(altered({orbital:{...source.orbital,minStars:240,maxStars:500}}));
 assert.equal(valid.orbital.minStars,240);assert.equal(valid.orbital.maxStars,500);
});
test("parser creates a bounded UI-only projection",()=>{
 const raw={...source,apiKey:"should-not-be-projected",orbital:{...source.orbital,endpoint:"should-not-be-projected"}};
 const parsed=parseUIConfig(raw);
 assert.ok(parsed);
 assert.equal("apiKey" in parsed,false);
 assert.equal("endpoint" in parsed.orbital,false);
});


import {capabilityScope} from "../src/control-scope.ts";
test("authenticated HTTPS Owner capability is bound to the current origin",()=>{
 const origin="https://fx.selence.online";
 const v={scope:"owner",control_actions:true,authenticated:true,transport:"HTTPS_OWNER_TUNNEL",origin};
 assert.equal(capabilityScope(v,origin),"OWNER");
 assert.equal(capabilityScope({...v,authenticated:false},origin),"UNVERIFIED");
 assert.equal(capabilityScope({...v,origin:"https://other.invalid"},origin),"UNVERIFIED");
 assert.equal(capabilityScope({...v,transport:"HTTPS_LAN_READ_ONLY"},origin),"UNVERIFIED");
 assert.equal(capabilityScope({...v,origin:"http://localhost"},"http://localhost"),"UNVERIFIED");
});
test("Viewer and unavailable capabilities never turn into Owner",()=>{
 assert.equal(capabilityScope({scope:"viewer",control_actions:false},"https://fx.selence.online"),"VIEWER");
 for(const bad of [null,{},[],{scope:"owner",control_actions:true}]){
  assert.equal(capabilityScope(bad,"https://fx.selence.online"),"UNVERIFIED");
 }
});


import {capabilityVersion} from "../src/control-scope.ts";
test("Owner portal version is a tag label separate from backend permission",()=>{
 assert.equal(capabilityVersion({release_tag:"v0.0.23"}),"v0.0.23");
 assert.equal(capabilityVersion({release_tag:"v0.2.33"}),"v0.2.33");
 for(const tag of ["5335d27","v1.0.0","v0.0.0","v0.0.23-dev",null])
  assert.equal(capabilityVersion({release_tag:tag}),null);
});

import {tickFresh} from "../src/tick-freshness.ts";
test("freshness tolerates reconnects but rejects stale, absent and future broker ticks",()=>{
 assert.equal(tickFresh(100000,100500),true);
 for(const stamp of [undefined,NaN,Infinity,85000,102001])assert.equal(tickFresh(stamp,100000),false);
 assert.equal(tickFresh(102000,100000),true);
});
test("market selection rotates every two seconds with bounded runtime override",()=>{
 assert.deepEqual(parseUIConfig(source).marketStream,{autoRotate:true,rotateMs:2000});
 const legacy={...source};delete legacy.marketStream;
 assert.deepEqual(parseUIConfig(legacy).marketStream,{autoRotate:true,rotateMs:2000});
 for(const rotateMs of [0,999,60001,Infinity,"2000"])
  assert.equal(parseUIConfig({...source,marketStream:{autoRotate:true,rotateMs}}),null);
 assert.equal(parseUIConfig({...source,marketStream:{autoRotate:false,rotateMs:3000}}).marketStream.autoRotate,false);
});

test("owner presentation defaults cap two novas, two-second cards and half-relevance news",()=>{
 assert.equal(DEFAULT_UI_CONFIG.orbital.maxConcurrentMeteors,2);
 assert.equal(DEFAULT_UI_CONFIG.supernova.detailMs,2000);
 assert.equal(DEFAULT_UI_CONFIG.news.meteorThreshold,.5);
 assert.equal(DEFAULT_UI_CONFIG.signalMatrix.cellPx,16);
 assert.equal(parseUIConfig({...source,signalMatrix:{...source.signalMatrix,paintMs:20}}),null);
});
