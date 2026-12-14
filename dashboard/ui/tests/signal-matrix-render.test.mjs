import assert from "node:assert/strict";
import {test} from "node:test";
import {createServer} from "vite";
import {chromium} from "playwright-core";

// Isolated renderer: deterministic broker-shaped tick progression, no API/control calls.
test("panel03 paints measured cells inside its visible panel",async()=>{
 const server=await createServer({envFile:false,cacheDir:"node_modules/.vite-signal-matrix-test",server:{host:"127.0.0.1",port:0,strictPort:false},logLevel:"error",plugins:[{name:"matrix-fixture",configureServer(server){
 server.middlewares.use(async(req,res,next)=>{
  if(req.url!=="/matrix-regression")return next();
  res.setHeader("Content-Type","text/html");
  res.end(await server.transformIndexHtml(req.url,`<html><head><link rel="icon" href="data:,"></head><body style="margin:0;background:#070310"><div id="root"></div><script type="module">
   import React from 'react';
   import {createRoot} from 'react-dom/client';
   import {SignalMatrix} from '/src/SignalMatrix.tsx';
   import '/src/live-cockpit.css';
   const clock=1793941289000;
   const histories=Object.fromEntries(['BTCUSDm','XAUUSDm'].map(symbol=>[symbol,Array.from({length:160},(_,id)=>({id:id+1,type:'tick',symbol,bid:100+id*.01,ask:101+id*.01,broker_time_ms:clock-1600+id*10,received_ms:clock-1600+id*10,age_at_receive_ms:0,spread:1}))]));
   const props={histories,liveTicks:Object.fromEntries(Object.entries(histories).map(([s,q])=>[s,q.at(-1)])),clock,stream:'CONNECTED',config:{cellPx:16,gapPx:4,paintMs:80}};
   window.matrixProps=props;
   window.renderMatrix=(next={})=>{Object.assign(props,next);root.render(React.createElement(SignalMatrix,props))};
   const root=createRoot(document.getElementById('root'));window.renderMatrix();
  </script></body></html>`));

 });
 }}]});
 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==="win32"?"C:/Program Files/Google/Chrome/Application/chrome.exe":"/usr/bin/chromium")});
  const page=await browser.newPage({viewport:{width:1440,height:900}});
  page.on('pageerror',e=>console.error(e.message));
  page.on('response',r=>{if(r.status()>=400)console.error(r.status(),r.url())});
  page.on('console',m=>{if(m.type()==='error')console.error(m.text())});
  await page.goto(server.resolvedUrls.local[0]+"matrix-regression");
  await page.waitForSelector('[role="gridcell"]');
  const measurement=await page.evaluate(()=>{
   const panel=document.querySelector('.lc-pulse-panel').getBoundingClientRect();
   const cells=[...document.querySelectorAll('[role="gridcell"]')];
   return {count:cells.length,panel:{x:panel.x,y:panel.y,width:panel.width,height:panel.height},visible:cells.filter(c=>{const r=c.getBoundingClientRect();return r.width>0&&r.height>0&&r.left>=panel.left&&r.right<=panel.right&&r.top>=panel.top&&r.bottom<=panel.bottom}).length,colors:[...new Set(cells.map(c=>getComputedStyle(c).backgroundColor))]};
  });
  assert.equal(measurement.count,112);
  assert.equal(measurement.visible,112,JSON.stringify(measurement));
  assert.ok(measurement.colors.length>1,JSON.stringify(measurement));
  // A stream restart clears history while the latest quote may still be fresh.
  // Do not paint retained historical colors as current measurements.
  await page.waitForTimeout(160);
  await page.evaluate(()=>window.renderMatrix({histories:{}}));
  await page.waitForFunction(()=>[...document.querySelectorAll('[role="gridcell"]')].every(c=>c.getAttribute('aria-label').includes('unavailable')));
  await page.waitForTimeout(250); // Let the configured background-color transition finish.
  const unknownColors=await page.locator('[role="gridcell"]').evaluateAll(cells=>[...new Set(cells.map(c=>getComputedStyle(c).backgroundColor))]);
  assert.deepEqual(unknownColors,['rgb(33, 16, 44)']);
  await page.evaluate(()=>{
   const histories=Object.fromEntries(Object.entries(window.matrixProps.liveTicks).map(([symbol,q])=>[symbol,Array.from({length:5},(_,i)=>({...q,id:200+i,bid:q.bid+i*.1,ask:q.ask+i*.1}))]));
   window.renderMatrix({histories});
  });
  await page.waitForFunction(()=>[...document.querySelectorAll('[role="gridcell"]')].every(c=>!c.getAttribute('aria-label').includes('unavailable')));
  await page.waitForTimeout(200);
  const recovered=await page.locator('[role="gridcell"]').evaluateAll(cells=>cells.every(c=>getComputedStyle(c).backgroundColor!=='rgb(33, 16, 44)'));
  assert.ok(recovered,'verified tick progression restores measured color after a reset');
  // Client wall-clock skew (+/-60s) must NEVER trigger false STALE when source + receipt are fresh
  await page.evaluate(()=>window.renderMatrix({clock:window.matrixProps.clock+60000}));
  await page.waitForTimeout(80);
  assert.equal(await page.locator('.lc-pulse-row.is-stale').count(),0);
  // Stale backend source age (>15s) or lost monotonic continuity MUST mark rows stale
  await page.evaluate(()=>{
   const staleTicks=Object.fromEntries(Object.entries(window.matrixProps.liveTicks).map(([s,q])=>[s,{...q,id:q.id+10,age_at_receive_ms:16000}]));
   window.renderMatrix({liveTicks:staleTicks});
  });
  await page.waitForFunction(()=>document.querySelectorAll('.lc-pulse-row.is-stale').length===8);
  assert.equal(await page.locator('.lc-pulse-row.is-stale').count(),8);
 }finally{await browser?.close();await server.close()}
});
