import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

function makeServer(){
 return createServer({cacheDir:'node_modules/.vite-toggle-failclosed',server:{host:'127.0.0.1',port:0,strictPort:false},logLevel:'error',plugins:[{name:'toggle-fail-fixture',configureServer(s){s.middlewares.use(async(req,res,next)=>{
  if(req.url!=='/toggle-fail-fixture')return next();
  res.setHeader('Content-Type','text/html');
  res.end(await s.transformIndexHtml(req.url,`<html><body><div id="root"></div><script type="module">
    import React from 'react';
    import {createRoot} from 'react-dom/client';
    import {StrategyControls} from '/src/StrategyControls.tsx';
    import {DEFAULT_UI_CONFIG} from '/src/ui-config.ts';
    import '/src/live-cockpit.css';
    createRoot(document.getElementById('root')).render(React.createElement(StrategyControls,{owner:true,pollMs:60000,config:DEFAULT_UI_CONFIG,readiness:{permission_ready:false}}));
  </script></body></html>`));
 });}}]});
}

test('failed strategy POST and failed readback never manufacture saved TRADE',async()=>{
 const server=await makeServer();
 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage({viewport:{width:500,height:600}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  let postCount=0;
  let breakGet=false;
  const strategy={id:'range_liquidity_trap',desired_mode:'shadow',saved_mode:'shadow',applied_mode:'shadow',effective_mode:'shadow',trade_allowed:true,parameters:{},parameters_fingerprint:'local-fixture',symbols:['EURUSD'],decision_timeframe:'M5'};
  const state={source:'active_strategy_config',observed_at:new Date().toISOString(),revision:'fixture-1',applied:true,compatible:true,armed:false,entries_allowed_by_control:false,strategies:[strategy]};
  await page.route('**/api/**',async route=>{
   const req=route.request();
   const pathname=new URL(req.url()).pathname;
   if(pathname==='/api/strategies'){
    if(breakGet)return route.abort();
    return route.fulfill({json:state});
   }
   if(pathname==='/api/strategy-ranking')return route.fulfill({json:{source:'forex_ai_strategy_ranking',currency:'USD',strategies:[]}});
   if(pathname==='/api/strategy-mode'&&req.method()==='POST'){
    postCount++;breakGet=true;
    return route.fulfill({status:409,json:{ok:false,error:'STRATEGY_REVISION_CONFLICT'}});
   }
   return route.abort();
  });
  await page.goto(server.resolvedUrls.local[0]+'toggle-fail-fixture');
  const sw=page.getByRole('switch',{name:'Trade Range Liquidity Trap'});
  await sw.waitFor();
  assert.equal(await sw.getAttribute('aria-checked'),'false');
  await sw.click();
  await page.waitForTimeout(900);
  assert.equal(postCount,1,'one click must produce one declined POST');
  assert.equal(await sw.getAttribute('aria-checked'),'false','POST failure must not be painted as saved TRADE');
  assert.equal(await page.locator('.lc-strategy-card.is-on').count(),0,'server never acknowledged TRADE');
  assert.equal(postCount,1,'no retry must turn one click into multiple writes');
  assert.deepEqual(errors,[]);
 }finally{await browser?.close();await server.close();}
});

test('an applied GET does not end the in-flight POST; matching dual ACK unlocks controls',async()=>{
 const server=await makeServer();
 let browser;
 let releasePost;
 const postGate=new Promise(resolve=>{releasePost=resolve;});
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage();
  const one={id:'range_liquidity_trap',desired_mode:'shadow',saved_mode:'shadow',applied_mode:'shadow',effective_mode:'shadow',trade_allowed:true,parameters:{},parameters_fingerprint:'one-fixture',symbols:['EURUSD'],decision_timeframe:'M5'};
  const two={...one,id:'second_fixture',parameters_fingerprint:'two-fixture'};
  const stamp=Date.now();
  const before={source:'active_strategy_config',observed_at:new Date(stamp).toISOString(),revision:'fixture-1',applied:true,compatible:true,armed:false,entries_allowed_by_control:false,strategies:[one,two]};
  const after={...before,observed_at:new Date(stamp+1).toISOString(),revision:'fixture-2',
   strategies:[{...one,desired_mode:'trade',saved_mode:'trade',applied_mode:'trade',effective_mode:'trade'},two]};
  let postStarted=false,posts=0;
  await page.route('**/api/**',async route=>{
   const {pathname}=new URL(route.request().url());
   if(pathname==='/api/strategies')return route.fulfill({json:postStarted?after:before});
   if(pathname==='/api/strategy-ranking')return route.fulfill({json:{source:'forex_ai_strategy_ranking',currency:'USD',strategies:[]}});
   if(pathname==='/api/strategy-mode'&&route.request().method()==='POST'){
    posts++;postStarted=true;
    await postGate;
    return route.fulfill({json:{ok:true,result:{...after,observed_at:before.observed_at,ack_verified:true}}});
   }
   return route.abort();
  });
  await page.goto(server.resolvedUrls.local[0]+'toggle-fail-fixture');
  const target=page.locator('[data-strategy-id="range_liquidity_trap"] [role="switch"]');
  const other=page.locator('[data-strategy-id="second_fixture"] [role="switch"]');
  await target.click();
  // This asserts a background GET actually arrived, not just a timer expiring.
  await page.waitForFunction(()=>document.querySelector('[data-strategy-id="range_liquidity_trap"] [role="switch"]')?.getAttribute('aria-checked')==='true');
  assert.equal(await target.isDisabled(),true,'an applied GET cannot complete an unrelated in-flight POST');
  assert.equal(await other.isDisabled(),true,'another row cannot race this request against the shared config revision');
  releasePost();
  await page.waitForFunction(()=>![...document.querySelectorAll('.lc-strategies [role="switch"]')].some(el=>el.disabled));
  assert.equal(posts,1);
 }finally{releasePost();await browser?.close();await server.close();}
});
