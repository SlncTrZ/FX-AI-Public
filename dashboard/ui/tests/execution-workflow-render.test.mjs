import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

test('workflow fits original narrow panel without trading requests',async()=>{
 const server=await createServer({cacheDir:'node_modules/.vite-workflow-test',server:{host:'127.0.0.1',port:5197,strictPort:true},logLevel:'error',plugins:[{name:'workflow-fixture',configureServer(s){s.middlewares.use(async(req,res,next)=>{
  if(req.url!=='/workflow-fixture')return next();
  res.setHeader('Content-Type','text/html');
  res.end(await s.transformIndexHtml(req.url,`<html><body style="margin:0"><div id="root" style="width:320px;height:480px"></div><script type="module">
   import React from 'react';
   import ReactDOM from 'react-dom/client';
   const {createRoot}=ReactDOM;
   import {ExecutionWorkflow} from '/src/ExecutionWorkflow.tsx';
   import '/src/live-cockpit.css';
   createRoot(document.getElementById('root')).render(React.createElement(ExecutionWorkflow));
  </script></body></html>`));
 });}}]});
 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage();let posts=0;
  page.on('pageerror',error=>console.error(error.message));
  page.on('console',message=>{if(message.type()==='error')console.error(message.text())});
  page.on('request',r=>{if(r.method()==='POST')posts++});
  await page.route('**/api/execution-workflow',route=>route.fulfill({json:{source:'execution_workflow_v1',as_of:new Date().toISOString(),candidate:{candidate_id:'fixture',strategy_id:'test',symbol:'EURUSD',generated_at_utc:new Date().toISOString()},status:'REPLAY',send_observed:false,ai:{confidence:null,threshold:null},candidates_by_id:{c4:{candidate:{candidate_id:'c4',strategy_id:'test',symbol:'EURUSD',generated_at_utc:new Date().toISOString()},stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:'unknown'})),send_observed:false,ai:{confidence:.91,threshold:.8}}},confidence_history:[.2,.3,.42,null,.91].map((confidence,i)=>({candidate_id:'c'+i,strategy_id:'test',symbol:'EURUSD',generated_at_utc:new Date(Date.now()-(5-i)*60000).toISOString(),confidence,threshold:.8,decision:'ALLOW'})),stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map((id,i)=>({id,label:id,status:i<3?'passed':i===3?'blocked':'unknown'}))}}));
  await page.goto(server.resolvedUrls.local[0]+'workflow-fixture');
  await page.locator('.lc-workflow-summary').first().filter({hasText:'EURUSD - Test'}).waitFor();
  assert.equal(await page.locator('.lc-flow-node').count(),5);
  assert.equal(await page.locator('.lc-candidate-id').textContent(),'ID · fixture');
  assert.equal(await page.locator('.lc-candidate-id').getAttribute('data-candidate-id'),'fixture');
  assert.equal(await page.locator('.lc-candidate-id').getAttribute('title'),'fixture');
  assert.equal(await page.getByText('CANDIDATE / JSON').count(),0);
  assert.deepEqual(await page.locator('.lc-flow-node > text:not(.lc-node-mark):not(.lc-ai-confidence)').allTextContents(),['START','FRESH RISK','BROKER CHECK','AI ADVISORY','EXECUTE']);
  assert.equal(await page.locator('.lc-flow-node > text.lc-ai-confidence').count(),0,'stage cards must not show sub-labels');
  const fits=await page.locator('.lc-workflow').evaluate(el=>({width:el.getBoundingClientRect().width,height:el.getBoundingClientRect().height,overflow:el.scrollWidth>el.clientWidth||el.scrollHeight>el.clientHeight}));
  assert.ok(fits.width<=320&&fits.height<=480&&!fits.overflow,JSON.stringify(fits));
  assert.equal(await page.locator('.lc-dial-band').count(),5);
  assert.equal(await page.locator('.lc-dial-needle').getAttribute('data-value'),'0.91');
  const graph=page.locator('.lc-confidence-history');
  assert.ok((await graph.boundingBox()).y>(await page.locator('.lc-workflow').boundingBox()).y);
  await graph.getByRole('button').nth(1).click();
  assert.equal(await page.locator('.lc-dial-needle').count(),0,'missing confidence must hide needle, not show zero');
  assert.equal(await page.locator('.lc-dial-value').textContent(),'N/A');
  await graph.getByRole('button').nth(2).click();
  await page.locator('.lc-dial-needle[data-value="0.42"]').waitFor();
  assert.equal(await page.locator('.lc-dial-needle').getAttribute('data-value'),'0.42');
  await graph.getByRole('button').first().click();
  assert.equal(await graph.locator('.lc-dial-navigation').count(),0);
  assert.equal(await page.locator('.lc-candidate-id').getAttribute('data-candidate-id'),'c4');
  assert.deepEqual(JSON.parse(await page.getByLabel('Candidate reference prices').textContent()),{symbol:'EURUSD',side:null,entry:null,sl:null,tp:null});
  const stack=await page.locator('.lc-workflow-stack').boundingBox();
  assert.ok(stack.height<=480);
  if(process.env.WORKFLOW_SCREENSHOT)await page.locator('.lc-workflow-stack').screenshot({path:process.env.WORKFLOW_SCREENSHOT});
  const groupedFixture=(fresh,ai,send,extra={})=>({source:'execution_workflow_v1',as_of:new Date().toISOString(),candidate:{candidate_id:'grouped',strategy_id:'test',symbol:'EURUSD',generated_at_utc:new Date().toISOString()},status:'REPLAY',send_observed:send,ai:{confidence:null,threshold:null},stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:id==='fresh'?fresh:id==='ai'?ai:id==='execute'&&!send?'unknown':'passed'})),...extra});
  await page.route('**/api/execution-workflow',route=>route.fulfill({json:groupedFixture('blocked','passed',false)}));
  await page.reload();
  await page.locator('.lc-flow-node.blocked').filter({hasText:'FRESH RISK'}).waitFor({timeout:6000});
  assert.equal(await page.locator('.lc-flow-node.passed').filter({hasText:'EXECUTE'}).count(),0);
  await page.route('**/api/execution-workflow',route=>route.fulfill({json:{...groupedFixture('passed','unknown',false),admission_reason:'NOT_EXECUTED_RUN_MODE',stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:id==='admission'?'blocked':id==='execute'||id==='ai'?'unknown':'passed'}))}}));
  await page.reload();
  await page.locator('.lc-flow-node.blocked').filter({hasText:'FRESH RISK'}).waitFor({timeout:6000});
  assert.equal(await page.locator('.lc-flow-node.blocked').filter({hasText:'RISK ENGINE'}).count(),0,'shadow admission must not masquerade as Risk Engine rejection');
  // Risk-rejected signal must not become a broker send; no Signal Shadow panel.
  await page.route('**/api/execution-workflow',route=>route.fulfill({json:{
    ...groupedFixture('passed','unknown',false,{
      shadow_replay:{worker:'STALE',heartbeat_utc:null,cursor_symbols:0}}),
    stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute']
      .map(id=>({id,label:id,status:id==='risk'?'blocked':id==='execute'||id==='ai'?'unknown':'passed'})),
    risk_reasons:['PRICE_TICK_ALIGNMENT'],
    price_normalization:{
      changed:true,tick_size:'0.01',
      raw_stop_loss:'3874.322657142857',normalized_stop_loss:'3874.33',
      raw_take_profit:'3822.906685714286',normalized_take_profit:'3822.91',
    },
  }}));
  await page.reload();
  await page.locator('.lc-candidate-id').filter({hasText:'ID · grouped'}).waitFor();
  assert.equal(await page.locator('.lc-candidate-id').textContent(),'ID · grouped');
  assert.equal(await page.getByRole('status',{name:'Broker tick normalization'}).count(),0);
  assert.equal(await page.getByText('BROKER GRID',{exact:false}).count(),0);
  assert.equal(await page.getByText('Strategy candidate unchanged',{exact:false}).count(),0);
  assert.equal(await page.getByText('SIGNAL SHADOW (INDEPENDENT)').count(),0);
  assert.equal(await page.getByText('Candidate outcome is tracked separately',{exact:false}).count(),0);
  assert.equal(await page.locator('[data-send-observed=true]').count(),0,'Risk-rejected signal must not become a broker send');

  await page.route('**/api/execution-workflow',route=>route.fulfill({json:groupedFixture('passed','unknown',true)}));
  await page.reload();
  await page.locator('.lc-flow-node.passed').filter({hasText:'EXECUTE'}).waitFor({timeout:8000});
  // An unavailable advisory must not visually veto an evidenced send.
  assert.equal(await page.locator('.lc-flow-node.unknown').filter({hasText:'AI ADVISORY'}).count(),1);
  // Browser clocks can be skewed; valid server-dated telemetry stays visible.
  await page.addInitScript(()=>{
   const actualNow=Date.now.bind(Date);
   Date.now=()=>actualNow()+120000;
  });
  await page.route('**/api/execution-workflow',route=>route.fulfill({
   headers:{Date:new Date().toUTCString()},json:groupedFixture('passed','unknown',false),
  }));
  await page.reload();
  await page.locator('.lc-workflow-summary').filter({hasText:'EURUSD - Test'}).waitFor({timeout:6000});
   assert.equal(await page.locator('.lc-confidence-history').getByText('Telemetry unavailable').count(),0);
  // Old data remains unavailable even with a response Date header.
  await page.route('**/api/execution-workflow',route=>route.fulfill({
   headers:{Date:new Date().toUTCString()},
   json:{...groupedFixture('passed','unknown',false),as_of:new Date(Date.now()-60000).toISOString()},
  }));
  await page.reload();
   const workflow=page.getByRole('region',{name:'Execution workflow',exact:true});
    await workflow.getByRole('alert').filter({hasText:'Telemetry unavailable'}).waitFor({timeout:6000});
    await workflow.getByText('Chi tiết lỗi',{exact:true}).click();
   await workflow.getByText('EXECUTION_WORKFLOW_TIME_UNVERIFIED',{exact:true}).waitFor();
  await page.route('**/api/execution-workflow',route=>route.fulfill({headers:{Date:new Date().toUTCString()},json:{source:'execution_workflow_v1',as_of:new Date().toISOString(),candidate:null,status:'ACCOUNT_UNAVAILABLE',send_observed:false,ai:{confidence:null,threshold:null},stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:'unknown'}))}}));
  await page.reload();
    await workflow.getByRole('alert').filter({hasText:'Account unverified'}).waitFor({timeout:5000});
    await workflow.getByText('Chi tiết lỗi',{exact:true}).click();
   await workflow.getByText('ACCOUNT_UNAVAILABLE',{exact:true}).waitFor();
  await page.route('**/api/execution-workflow',route=>route.fulfill({json:{source:'execution_workflow_v1',as_of:new Date().toISOString(),candidate:{candidate_id:'bad',strategy_id:'malformed',symbol:'EURUSD',generated_at_utc:new Date().toISOString()},status:'REPLAY',send_observed:true,ai:{confidence:null,threshold:null},stages:Array.from({length:10},()=>({id:'execute',label:'execute',status:'passed'}))}}));
  await page.reload();
    await workflow.getByRole('alert').filter({hasText:'Telemetry unavailable'}).waitFor({timeout:5000});
    await workflow.getByText('Chi tiết lỗi',{exact:true}).click();
   await workflow.getByText('EXECUTION_WORKFLOW_RESPONSE_INVALID',{exact:true}).waitFor();
  assert.equal(await page.locator('.lc-flow-node.passed').count(),0);
  const message='Chưa đọc được dữ liệu thực thi.';
  await page.route('**/api/execution-workflow',route=>route.fulfill({status:503,json:{error:'TELEMETRY_UNAVAILABLE',message}}));
  await page.reload();
  await workflow.getByRole('alert').filter({hasText:message}).waitFor({timeout:5000});
  const code=workflow.getByText('TELEMETRY_UNAVAILABLE',{exact:true});
  assert.equal(await code.isVisible(),false);
  await workflow.getByText('Chi tiết lỗi',{exact:true}).click();
  await code.waitFor({timeout:5000});
  assert.equal(posts,0);
 }finally{await browser?.close();await server.close()}
});
