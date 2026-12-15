import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdirSync} from 'node:fs';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

// Explicit display-only fixtures: never contact the application or a broker.
test('selected advisory inspector is truthful, readable and local at desktop and narrow widths',async()=>{
 const server=await createServer({cacheDir:'node_modules/.vite-confidence-test',server:{host:'127.0.0.1',port:5198,strictPort:true},logLevel:'error',plugins:[{name:'confidence-fixture',configureServer(s){s.middlewares.use(async(req,res,next)=>{
  if(req.url!=='/confidence-fixture')return next();
  res.setHeader('Content-Type','text/html');
  res.end(await s.transformIndexHtml(req.url,`<html><body style="margin:0;background:#100b18;color:#eee"><div id="fixture" style="width:380px;height:740px"><div style="position:absolute;top:0;left:400px">DISPLAY-ONLY FIXTURE</div><div id="root" style="height:100%"></div></div><script type="module">
   import React from 'react';import ReactDOM from 'react-dom/client';import {ExecutionWorkflow} from '/src/ExecutionWorkflow.tsx';import '/src/live-cockpit.css';
   ReactDOM.createRoot(document.getElementById('root')).render(React.createElement(ExecutionWorkflow));
  </script></body></html>`));
 });}}]});
 let browser;
 try{
  await server.listen();browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage({viewport:{width:1440,height:1000},reducedMotion:'reduce'});let mutations=0;const errors=[];
  page.on('request',r=>{if(!['GET','HEAD'].includes(r.method()))mutations++});page.on('pageerror',e=>errors.push(e.message));
  const generated='2026-11-11T01:00:00Z', assessed='2026-11-11T01:00:12Z';
  const stages=['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:'unknown'}));
  const fixture=()=>({candidates_by_id:{old:{candidate:{candidate_id:'old',strategy_id:'fixture-strategy',symbol:'EURUSD',generated_at_utc:generated,side:'BUY',entry:1.1,sl:1.09,tp:1.12},stages,send_observed:false,ai:{confidence:0,threshold:.8}}},source:'execution_workflow_v1',as_of:new Date().toISOString(),status:'REPLAY',candidate:{candidate_id:'live',strategy_id:'active-strategy',symbol:'EURUSD',generated_at_utc:generated},send_observed:false,ai:{confidence:null,threshold:null},observation_worker:{worker:'NO_HEARTBEAT',heartbeat_utc:null},stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:'unknown'})),confidence_history:[
   {candidate_id:'old',confidence:0,assessment_status:'COMPLETED',decision:'INSUFFICIENT'},
   {candidate_id:'missing',confidence:null,assessment_status:'NOT_ASSESSED',decision:'UNKNOWN'},
   {candidate_id:'error',confidence:null,assessment_status:'UNAVAILABLE',decision:'UNKNOWN',reason:'Provider timed out.'},
   {candidate_id:'pending',confidence:null,assessment_status:'PENDING',decision:'UNKNOWN'},
   {candidate_id:'complete',macro:{pass1:{},pass2:{status:'REVIEWED',verdict:'SUITABLE',confidence:.42,threshold:.3}},confidence:1,assessment_status:'COMPLETED',decision:'INSUFFICIENT',reason:'Spread evidence does not support this candidate.',model_name:'fixture-model',assessed_at_utc:assessed}
  ].map(p=>({strategy_id:'fixture-strategy',symbol:'EURUSD',side:'BUY',generated_at_utc:generated,threshold:.8,...p}))});
  await page.route('**/api/execution-workflow',r=>r.fulfill({json:fixture()}));
  await page.goto(server.resolvedUrls.local[0]+'confidence-fixture');
  const panel=page.getByRole('region',{name:'Candidate confidence history'});
  await panel.getByRole('button').first().waitFor({timeout:4000});
  assert.equal(await panel.getByRole('button').count(),5);
  assert.equal(await panel.locator('.lc-confidence-inspector').count(),0);
  assert.doesNotMatch(await panel.textContent(),/Decision ·|No reason recorded|Assessed time|Advisory only|fixture-model/);
  for(const rowText of await panel.locator('.lc-candidate-recent button').allTextContents()){
   assert.doesNotMatch(rowText,/Fixture-Strategy|fixture-strategy/i,'Candidate list must not display strategy name');
   assert.match(rowText,/[BS] · EUR/);
   assert.match(rowText,/\d{2}:\d{2}:\d{2}/);
  }
  const stratLoc=panel.locator('.lc-confidence-footer .lc-confidence-strategy');
  assert.equal(await stratLoc.textContent(),'Fixture-Strategy');
  const stratGeo=await panel.evaluate(el=>{const pr=el.getBoundingClientRect(),sr=el.querySelector('.lc-confidence-strategy').getBoundingClientRect(),sp=el.querySelector('.lc-confidence-split').getBoundingClientRect();return {leftOffset:sr.left-pr.left,belowSplit:sr.top>=sp.bottom-1,withinPanel:sr.bottom<=pr.bottom+1};});
  assert.ok(stratGeo.leftOffset<=20&&stratGeo.belowSplit&&stratGeo.withinPanel,JSON.stringify(stratGeo));
  assert.equal(await panel.locator('.lc-dial-needle').getAttribute('data-value'),'1');
  assert.equal(await panel.getByRole('img').getAttribute('aria-label'),'AI confidence 1.00, scale 0 to 1; reference 0.80');
  assert.equal(await panel.getByRole('status').textContent(),'Candidate AI · Macro P2 0.42');
  await panel.getByRole('button').nth(1).click();assert.equal(await panel.locator('.lc-dial-needle').count(),0);
  assert.match(await panel.getByRole('status').textContent(),/Worker offline/);
  await panel.getByRole('button').nth(2).click();assert.equal(await panel.locator('.lc-dial-needle').count(),0);
   assert.equal(await panel.getByRole('status').textContent(),'AI unavailable');
   assert.equal(await panel.getByRole('status').getAttribute('title'),'AI_ASSESSMENT_UNAVAILABLE');
   assert.equal(await panel.getByRole('status').getAttribute('data-ai-assessment-status'),'UNAVAILABLE');
  await panel.getByRole('button').nth(3).click();assert.equal(await panel.locator('.lc-dial-needle').count(),0);
  await panel.getByRole('button').nth(4).focus();await page.keyboard.press('Enter');assert.equal(await panel.locator('.lc-dial-needle').getAttribute('data-value'),'0');
  assert.match(await page.locator('.lc-workflow-summary').first().textContent(),/Fixture-Strategy/);
  assert.equal(await page.locator('.lc-candidate-id').getAttribute('data-candidate-id'),'old');
  assert.equal(JSON.parse(await page.getByLabel('Candidate reference prices').textContent()).entry,1.1);
  await page.getByRole('button',{name:'LIVE',exact:true}).click();
  assert.equal(await page.locator('.lc-candidate-id').getAttribute('data-candidate-id'),'live');
  await panel.getByRole('button').first().click();
  const evidence=process.env.CONFIDENCE_EVIDENCE_DIR;
  if(evidence)mkdirSync(evidence,{recursive:true});
  for(const [name,width,height] of [['desktop',380,740],['narrow',320,560]]){
   await page.setViewportSize({width:name==='desktop'?1440:375,height:1000});
   await page.locator('#fixture').evaluate((el,{width,height})=>{el.style.width=width+'px';el.style.height=height+'px'},{width,height});
   const fits=await panel.evaluate(el=>({width:el.getBoundingClientRect().width,horizontalOverflow:el.scrollWidth>el.clientWidth,verticalOverflow:el.scrollHeight>el.clientHeight}));assert.ok(fits.width<=width&&!fits.horizontalOverflow,JSON.stringify(fits));if(name==='desktop')assert.equal(fits.verticalOverflow,false,JSON.stringify(await panel.evaluate(el=>({height:el.clientHeight,scroll:el.scrollHeight,children:[...el.children].map(c=>({class:c.className,height:c.getBoundingClientRect().height}))}))));
   const rows=await panel.locator('.lc-candidate-recent').evaluate(el=>({clipped:el.scrollHeight>el.clientHeight}));assert.equal(rows.clipped,false,`${name}: all five rows must fit`);

   if(evidence)await panel.screenshot({path:evidence+'/'+name+'-completed.png'});
   for(const [idx,state] of [[1,'pending'],[2,'unavailable']]){await panel.getByRole('button').nth(idx).click();if(evidence)await panel.screenshot({path:evidence+'/'+name+'-'+state+'.png'});}
   await panel.getByRole('button').first().click();
  }
  // Untrusted optional fields must not crash React or become fabricated evidence.
  const malformed=fixture();Object.assign(malformed.confidence_history[4],{reason:{text:'bad'},model_name:42,assessed_at_utc:'bad',decision:'ALLOW',assessment_status:'PENDING',confidence:true});
  await page.route('**/api/execution-workflow',r=>r.fulfill({json:malformed}));await page.reload();await panel.getByRole('button').first().waitFor();
  assert.doesNotMatch(await panel.textContent(),/ALLOW/);assert.equal(await panel.locator('.lc-dial-needle').count(),0);
  assert.deepEqual(errors,[]);assert.equal(mutations,0);
 }finally{await browser?.close();await server.close()}
});
