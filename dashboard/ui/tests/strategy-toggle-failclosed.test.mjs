import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

test('failed strategy POST and failed readback never manufacture saved TRADE',async()=>{
 const server=await createServer({cacheDir:'node_modules/.vite-toggle-failclosed',server:{host:'127.0.0.1',port:0,strictPort:false},logLevel:'error',plugins:[{name:'toggle-fail-fixture',configureServer(s){s.middlewares.use(async(req,res,next)=>{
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
