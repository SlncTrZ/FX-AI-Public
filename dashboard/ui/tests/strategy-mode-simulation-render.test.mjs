import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

test('strategy modes remain distinct from simulation statistics and broker permission', async()=>{
 const server=await createServer({cacheDir:'node_modules/.vite-strategy-mode-test',server:{host:'127.0.0.1',port:5298,strictPort:false},logLevel:'error',plugins:[{name:'strategy-mode-fixture',configureServer(s){s.middlewares.use(async(req,res,next)=>{
  if(req.url!=='/strategy-mode-fixture')return next();
  res.setHeader('Content-Type','text/html');
  res.end(await s.transformIndexHtml(req.url,`<html><body style="margin:0"><div id="root" class="lc-root" style="width:320px"></div><script type="module">
   import React from 'react'; import {createRoot} from 'react-dom/client';
   import {StrategyControls} from '/src/StrategyControls.tsx';
   import {DEFAULT_UI_CONFIG} from '/src/ui-config.ts'; import '/src/live-cockpit.css';
   createRoot(document.getElementById('root')).render(React.createElement(StrategyControls,{owner:true,pollMs:60000,config:DEFAULT_UI_CONFIG,readiness:{permission_ready:false}}));
  </script></body></html>`));
 });}}]});
 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage({viewport:{width:400,height:600}});const errors=[];let mutations=0;
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(!['GET','HEAD'].includes(r.method()))mutations++});
  const strategy={id:'range_liquidity_trap',desired_mode:'trade',saved_mode:'trade',applied_mode:'trade',effective_mode:'trade',trade_allowed:true,parameters:{},parameters_fingerprint:'fixture-fingerprint',symbols:['EURUSD'],decision_timeframe:'M5'};
  let state={source:'active_strategy_config',observed_at:new Date().toISOString(),revision:'fixture-1',applied:true,compatible:true,armed:false,entries_allowed_by_control:true,strategies:[strategy]};
  let ranking={source:'forex_ai_strategy_ranking',currency:'USD',status:'RANKED',history_scope:'WINDOW',window_seconds:86400,session_started_at:null,strategies:[{strategy_id:strategy.id,rank:1,net_pnl:12.5,shadow_wr:62.5,shadow_orders:8,shadow_signals:11}],instances:[{instance_id:strategy.id,strategy_id:strategy.id,rank:1,net_pnl:9,closed:2,wins:1,losses:1,pending:0,excluded:0,shadow_orders:3,shadow_wr:50,shadow_closed:2,shadow_signals:4,shadow_be:1,shadow_time:2}]};
  await page.route('**/api/**',route=>{
   const url=new URL(route.request().url());
   if(url.pathname==='/api/strategies')return route.fulfill({json:state});
   if(url.pathname==='/api/strategy-ranking')return route.fulfill({json:ranking});
   return route.abort();
  });
  const load=async()=>{await page.goto(server.resolvedUrls.local[0]+'strategy-mode-fixture');await page.getByRole('switch',{name:'Trade Range Liquidity Trap'}).waitFor()};
  await load();
  const card=page.locator('.lc-strategy-card');
  assert.match(await page.locator('.lc-strategy-group-title').innerText(),/EURUSD · M5/);
  assert.match(await card.locator('.lc-strategy-title-text').innerText(),/EURUSD Range Liquidity Trap M5/);
  assert.match(await card.textContent(),/MODE · saved=trade · applied=trade · effective=shadow/);
  assert.match(await card.textContent(),/SIMULATION · VIRTUAL PnL \+12\.50 USD \(24h\) · LIFETIME WR 62\.5% · 11 shadow entries/);
  assert.doesNotMatch(await card.textContent(),/SHADOW|BROKER PnL|READY/);
  assert.equal(await page.getByRole('switch').getAttribute('aria-checked'),'true');
  assert.equal(await card.getAttribute('data-readiness'),'DISARMED');
  await page.locator('.lc-strategy-name').click();
  const details=page.locator('.lc-strategy-detail');
  assert.equal(await details.locator('.lc-certification-block').count(),1);
  assert.equal(await details.locator('.lc-certification-block strong').innerText(),'CERTIFICATION · EURUSD');
  assert.match(await details.textContent(),/INSTANCE SHADOW PnL: 9\.00 USD · WR: 50\.0% · Entries: 4 \(simulated\)/);
  assert.match(await details.textContent(),/SHADOW OUTCOMES · TP 0 · SL 0 · BE 1 · TIME 2/);
  assert.doesNotMatch(await details.textContent(),/REALIZED|BROKER PnL/);
  assert.match(await details.textContent(),/SAVE OPERATING PROFILE/);
  assert.match(await details.textContent(),/STATUS · NOT PROVIDED/);
  assert.doesNotMatch(await details.textContent(),/Stage 4|PF: N\/A/);
  assert.doesNotMatch(await details.textContent(),/12\.50|62\.5%/);
  await page.locator('.lc-strategy-name').click();
  for(const width of [320,400]){
   await page.setViewportSize({width,height:600});
   const fit=await card.evaluate(el=>({width:el.getBoundingClientRect().width,overflow:el.scrollWidth>el.clientWidth}));
   assert.ok(fit.width<=320&&!fit.overflow,JSON.stringify(fit));
  }
  if(process.env.STRATEGY_MODE_SCREENSHOT)await card.screenshot({path:process.env.STRATEGY_MODE_SCREENSHOT});
  ranking={...ranking,session_started_at:'2026-11-11T00:00:00Z'};
  state={...state,applied:false,strategies:[{...strategy,applied_mode:null}]};
  await load();
  assert.match(await card.textContent(),/MODE · saved=trade · applied=pending · effective=shadow/);
  assert.match(await card.textContent(),/SIMULATION · VIRTUAL PnL \+12\.50 USD \(24h ∩ session\) · SESSION WR 62\.5% · 11 shadow entries/);
   await page.getByRole('status').filter({hasText:'Đang chờ xác nhận áp dụng'}).waitFor();
  state={...state,applied:true,armed:true};
  await load();
  assert.match(await card.textContent(),/MODE · saved=trade · applied=trade · effective=trade/);
  assert.equal(await card.getAttribute('data-readiness'),'TERMINAL_BLOCKED');
  assert.match(await card.textContent(),/SIMULATION/);
  assert.doesNotMatch(await card.textContent(),/READY/);
  state={...state,strategies:[{...strategy,desired_mode:'shadow',saved_mode:'shadow',applied_mode:'shadow'}]};
  ranking={...ranking,session_started_at:null,strategies:[]};
  await load();
  assert.match(await card.textContent(),/MODE · saved=shadow · applied=shadow · effective=shadow/);
  assert.match(await card.textContent(),/SIMULATION · RANKING UNAVAILABLE · LIFETIME WR N\/A · ENTRIES UNAVAILABLE · UNRANKED/);
  assert.equal(await page.getByRole('switch').getAttribute('aria-checked'),'false');
  ranking={...ranking,history_scope:'ALL_RETAINED',session_started_at:'2026-11-11T00:00:00Z',
   strategies:[{strategy_id:strategy.id,rank:1,net_pnl:103,shadow_wr:64,shadow_orders:20,shadow_signals:21}]};
  state={...state,strategies:[{...strategy,desired_mode:'trade',saved_mode:'trade',applied_mode:'trade'}]};
  await load();
  assert.match(await card.textContent(),/SIMULATION · VIRTUAL PnL \+103\.00 USD \(ALL\) · LIFETIME WR 64\.0% · 21 shadow entries/);
  assert.doesNotMatch(await card.textContent(),/∩ session|SESSION WR/);
  assert.equal(mutations,0);assert.deepEqual(errors,[]);
 }finally{await browser?.close();await server.close()}
});
