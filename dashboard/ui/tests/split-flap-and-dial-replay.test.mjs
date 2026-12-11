import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

test('candidate JSON split-flap, 3-decimal SL/TP, and dial replay animation contract',async()=>{
 const server=await createServer({
  cacheDir:'node_modules/.vite-split-flap-test',
  server:{host:'127.0.0.1',port:5199,strictPort:false},
  logLevel:'error',
  plugins:[{
   name:'split-flap-fixture',
   configureServer(s){
    s.middlewares.use(async(req,res,next)=>{
     if(req.url!=='/split-flap-fixture')return next();
     res.setHeader('Content-Type','text/html');
     res.end(await s.transformIndexHtml(req.url,`<html><body style="margin:0;background:#0d0814;color:#eee">
      <div id="root" style="width:360px;height:720px"></div>
      <script type="module">
       import React from 'react';
       import ReactDOM from 'react-dom/client';
       import {ExecutionWorkflow} from '/src/ExecutionWorkflow.tsx';
       import '/src/live-cockpit.css';
       ReactDOM.createRoot(document.getElementById('root')).render(React.createElement(ExecutionWorkflow));
      </script>
     </body></html>`));
    });
   }
  }]
 });

 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({
   headless:true,
   executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')
  });
  const page=await browser.newPage({viewport:{width:1280,height:800}});
  const pageErrors=[];
  page.on('pageerror',err=>pageErrors.push(err.message));

  const nowIso=new Date().toISOString();
  await page.route('**/api/execution-workflow',r=>r.fulfill({
   json:{
    source:'execution_workflow_v1',
    as_of:nowIso,
    status:'REPLAY',
    candidate:{
     candidate_id:'cand-flap-test-1',
     strategy_id:'macro_fundamental_event',
     symbol:'XAUUSDc',
     generated_at_utc:nowIso,
     side:'BUY',
     entry:2650.12345,
     sl:2642.9876543,
     tp:2675.5555555,
    },
    send_observed:true,
    broker_fill_confirmed:false,
    ai:{confidence:0.88,threshold:0.70},
    stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:'passed'})),
    confidence_history:[{
     candidate_id:'cand-flap-test-1',
     strategy_id:'macro_fundamental_event',
     symbol:'XAUUSDc',
     side:'BUY',
     generated_at_utc:nowIso,
     confidence:0.88,
     threshold:0.70,
     decision:'SUITABLE',
     assessment_status:'COMPLETED',
    }],
   }
  }));

  await page.goto(server.resolvedUrls.local[0]+'split-flap-fixture');

  // 1. Panel 07 checks: canonical symbol (no 'c'), 3-decimal SL/TP, no extra prose
  await page.locator('.lc-workflow-summary').first().filter({hasText:'XAUUSD - Macro Fundamental'}).waitFor({timeout:5000});
  const panel07Text=await page.locator('.lc-workflow').textContent();
  assert.doesNotMatch(panel07Text,/XAUUSDc/,'Panel 07 must not show trailing broker suffix');
  assert.doesNotMatch(panel07Text,/Reference prices/i,'Reference prices prose must be removed');
  assert.doesNotMatch(panel07Text,/SENT TO MT5|BROKER FILLED/,'SENT TO MT5 prose footer must be removed');

  // 2. Candidate JSON valid JSON parsing with rounded SL and TP
  const rawJson=await page.getByLabel('Candidate reference prices').textContent();
  const parsed=JSON.parse(rawJson);
  assert.equal(parsed.symbol,'XAUUSD');
  assert.equal(parsed.side,'BUY');
  assert.equal(parsed.sl,2642.988);
  assert.equal(parsed.tp,2675.556);

  // 3. Split-Flap Display: 5 flap cells rendered
  const flapCells=page.locator('.lc-flap-val');
  assert.equal(await flapCells.count(),5);
  for(let i=0;i<5;i++){
   const ghost=await flapCells.nth(i).getAttribute('data-flap');
   assert.ok(typeof ghost==='string'&&ghost.length>0,`Flap cell ${i} must have data-flap`);
  }
  // Plain JSON text: no card/capsule around symbol, side, entry, SL, TP.
  const styles=await flapCells.first().evaluate(el=>({
    border:getComputedStyle(el).borderTopWidth,
    background:getComputedStyle(el).backgroundColor,
    padding:getComputedStyle(el).paddingLeft,
    containerBorder:getComputedStyle(el.closest('.lc-candidate-inspector')).borderLeftWidth,
  }));
  assert.equal(styles.border,'0px');
  assert.equal(styles.padding,'0px');
  assert.equal(styles.background,'rgba(0, 0, 0, 0)');
  assert.equal(styles.containerBorder,'0px');

  // 4. Panel 08 candidate confidence: canonical symbol, strategy at bottom-left, dial needle at 0.88
  const panel08Recent=await page.locator('.lc-candidate-recent').textContent();
  assert.doesNotMatch(panel08Recent,/XAUUSDc/);
  assert.match(panel08Recent,/B · XAU/);
  assert.equal(await page.locator('.lc-confidence-footer .lc-confidence-strategy').textContent(),'Macro Fundamental Event');
  assert.equal(await page.locator('.lc-dial-needle').getAttribute('data-value'),'0.88');

  // 5. Dial animation executes smoothly without throwing errors
  await page.waitForTimeout(1200);
  assert.deepEqual(pageErrors,[]);
 }finally{
  await browser?.close();
  await server.close();
 }
});
