import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

test('Macro V2 UI flow: 04 News Pass 1 -> 01 Orbital deduped meteor + stage -> 07/08 two-pass workflow',async()=>{
 const server=await createServer({
  cacheDir:'node_modules/.vite-macro-v2-test',
  server:{host:'127.0.0.1',port:0,strictPort:false,hmr:false},
  logLevel:'error',
  plugins:[{
   name:'macro-v2-fixture',
   configureServer(s){
    s.middlewares.use(async(req,res,next)=>{
     if(req.url!=='/macro-v2-fixture')return next();
     res.setHeader('Content-Type','text/html');
     res.end(await s.transformIndexHtml(req.url,`<html><body style="margin:0;background:#080412;color:#eee">
      <div id="root" style="width:1280px;height:760px;display:grid;grid-template-columns:360px 1fr 360px;gap:8px;padding:8px;box-sizing:border-box"></div>
      <script type="module">
       import React from 'react';
       import ReactDOM from 'react-dom/client';
       import {NewsTerminal} from '/src/NewsTerminal.tsx';
       import {OrbitalGraph} from '/src/OrbitalGraph.tsx';
       import {ExecutionWorkflow} from '/src/ExecutionWorkflow.tsx';
       import {DEFAULT_UI_CONFIG} from '/src/ui-config.ts';
       import '/src/live-cockpit.css';
       const cfg={...DEFAULT_UI_CONFIG,news:{...DEFAULT_UI_CONFIG.news,pollMs:180},supernova:{...DEFAULT_UI_CONFIG.supernova,pollMs:180,detailMs:4000},effects:{...DEFAULT_UI_CONFIG.effects,reducedMotion:'always'}};
       const onMeteor=(fingerprint,asset,meta)=>{
        if(!meta?.macroPass1)return;
        const symbol=asset==='xau'?'XAUUSD':'BTCUSD';
        const meteorId=meta.meteor_id||('macro:'+(meta.news_id||fingerprint)+':'+asset);
        window.dispatchEvent(new CustomEvent('forex-ai:macro-meteor',{detail:{
         id:meteorId,meteor_id:meteorId,macro_flow_id:meta.macro_flow_id,news_id:meta.news_id,
         kind:'news',symbol,side:meta.direction,label:'MACRO #1 '+meta.direction,
         verdict:meta.direction,confidence:meta.direction_confidence,stage:'PASS1_APPROVED',
         occurred_at:meta.reviewed_at||new Date().toISOString(),
        }}));
       };
       ReactDOM.createRoot(document.getElementById('root')).render(
        React.createElement(React.Fragment,null,
         React.createElement(ExecutionWorkflow),
         React.createElement('div',{className:'lc-stage',style:{display:'flex',flexDirection:'column',height:'100%'}},
          React.createElement(OrbitalGraph,{nodes:[],config:cfg,reportReceipts:false})
         ),
         React.createElement(NewsTerminal,{onMeteor,config:cfg.news})
        )
       );
      </script></body></html>`));
    });
   },
  }],
 });

 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({
   headless:true,
   executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium'),
  });
  const page=await browser.newPage({viewport:{width:1400,height:900},reducedMotion:'reduce'});
  const pageErrors=[];
  page.on('pageerror',e=>pageErrors.push(e.message));

  let newsPoll=0;
  let researchPoll=0;
  let fillConfirmed=false;
  const nid='nid_macro_e2e_1';
  const meteorId=`macro:${nid}:xau`;
  const flowId=`${nid}:XAUUSD`;
  const nowIso=()=>new Date().toISOString();

  await page.route('**/api/news',route=>{
   newsPoll++;
   const items=newsPoll<2?[]:[{
    fingerprint:'a'.repeat(64),
    news_id:nid,
    source:'Slnc_finance',
    headline:'Federal Reserve signals immediate liquidity expansion',
    status:'REVIEWED',
    published_at:nowIso(),
    reviewed_at:nowIso(),
    relevance:{xau:0.91,btc:0.35},
    pass1:{
     xau:{asset:'XAUUSD',direction:'BUY',impact_score:0.91,direction_confidence:0.86,passed:true,reason:'PASS1_APPROVED',macro_flow_id:flowId,meteor_id:meteorId},
     btc:{asset:'BTCUSD',direction:'NONE',impact_score:0.35,direction_confidence:0.40,passed:false,reason:'PASS1_NO_DIRECTION',macro_flow_id:`${nid}:BTCUSD`,meteor_id:`macro:${nid}:btc`},
    },
   }];
   return route.fulfill({json:{source:'forex_ai_news_relevance_audit',policy_version:'news-relevance-v2',generated_at:nowIso(),news:items,thresholds:{dismiss:0.4,meteor:0.7},diagnostic_only:true}});
  });

  await page.route('**/api/research-events**',route=>{
   researchPoll++;
   if(researchPoll===1){
    return route.fulfill({json:{source:'forex_ai_research_events',cursor:10,events:[]}});
   }
   // Emit duplicate MACRO_PASS1_APPROVED (must dedupe with NewsTerminal meteor!) + stage progression!
   return route.fulfill({json:{
    source:'forex_ai_research_events',
    cursor:13,
    events:[
     {id:'11',kind:'news',symbol:'XAUUSD',side:'BUY',label:'MACRO #1 BUY',verdict:'BUY',confidence:0.86,news_id:nid,macro_flow_id:flowId,meteor_id:meteorId,stage:'PASS1_APPROVED',occurred_at:nowIso()},
     {id:'12',kind:'macro_stage',symbol:'XAUUSD',label:'PASS2 APPROVED',verdict:'PASS2_APPROVED',confidence:null,news_id:nid,macro_flow_id:flowId,meteor_id:meteorId,stage:'BROKER_FILLED',occurred_at:nowIso()},
    ],
   }});
  });

  await page.route('**/api/execution-workflow',route=>{
   const macroFlow={
    macro_flow_id:flowId,
    news_id:nid,
    asset:'XAUUSD',
    meteor_id:meteorId,
    headline:'Federal Reserve signals immediate liquidity expansion',
    pass1:{direction:'BUY',impact_score:0.91,direction_confidence:0.86,status:'REVIEWED',passed:true,reason:'PASS1_APPROVED'},
    pass2:{verdict:'SUITABLE',confidence:0.83,status:'REVIEWED',passed:true,reason:'PASS2_APPROVED',threshold:0.70},
    stage:fillConfirmed?'BROKER_FILLED':'ORDER_SENT',
    seq:fillConfirmed?4:3,
    updated_at_utc:nowIso(),
   };
   return route.fulfill({json:{
    source:'execution_workflow_v1',
    as_of:nowIso(),
    status:'REPLAY',
    send_observed:true,
    broker_fill_confirmed:fillConfirmed,
    ai:{confidence:null,threshold:null},
    candidate:{candidate_id:'cand-macro-ui-1',strategy_id:'macro_fundamental_event_v1',symbol:'XAUUSDc',generated_at_utc:nowIso(),side:'BUY',entry:2700.12,sl:2693.123456,tp:2714.987654},
    macro_flow:macroFlow,
    stages:['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'].map(id=>({id,label:id,status:'passed'})),
    confidence_history:[{
     candidate_id:'cand-macro-ui-1',strategy_id:'macro_fundamental_event_v1',symbol:'XAUUSDc',side:'BUY',
     generated_at_utc:nowIso(),confidence:null,threshold:null,decision:'UNKNOWN',
     assessment_status:'NOT_ASSESSED',macro:macroFlow,
    }],
   }});
  });

  await page.goto(server.resolvedUrls.local[0]+'macro-v2-fixture');
  // Panel 04 shows Pass 1 BUY badge
  await page.locator('.lc-news-p1-buy').filter({hasText:'Au P1 PASS · BUY 0.86'}).waitFor({timeout:6000});
  // Panel 01 shows canonical deduplicated meteor card with live stage BROKER FILLED
  const cards=page.locator(`.lc-supernova-card[data-event-id="${meteorId}"]`);
  await cards.waitFor({timeout:6000});
  assert.equal(await cards.count(),1,'Canonical meteor_id must never duplicate across 04 and research-events');
  await page.locator('.lc-supernova-stage').filter({hasText:'BROKER FILLED'}).waitFor({timeout:6000});
  // Panel 07 canonicalizes XAUUSDc -> XAUUSD, rounds SL/TP to 3 decimals, and omits Reference prices / SENT TO MT5 prose
  await page.locator('.lc-workflow-summary').first().filter({hasText:'XAUUSD - Macro Fundamental'}).waitFor({timeout:4000});
  assert.doesNotMatch(await page.locator('.lc-workflow').textContent(),/Reference prices|SENT TO MT5|BROKER FILLED|XAUUSDc/);
  const jsonObj=JSON.parse(await page.getByLabel('Candidate reference prices').textContent());
  assert.equal(jsonObj.symbol,'XAUUSD');
  assert.equal(jsonObj.sl,2693.123);
  assert.equal(jsonObj.tp,2714.988);
  assert.equal(await page.locator('.lc-flap-val').count(),5);
  assert.equal(await page.locator('.lc-workflow').getAttribute('data-broker-filled'),'false');
  // Panel 08 shows Macro P2 separately, without a Candidate AI score or reference.
  assert.doesNotMatch(await page.locator('.lc-candidate-recent').textContent(),/XAUUSDc/);
  assert.match(await page.locator('.lc-candidate-recent').textContent(),/B · XAU/);
  const history=page.getByRole('region',{name:'Candidate confidence history'});
  assert.equal(await history.getByRole('status').textContent(),'Not assessed · Macro P2 0.83');
  assert.equal(await history.locator('.lc-dial-needle').count(),0);
  assert.equal(await history.getByRole('img').getAttribute('aria-label'),'AI confidence N/A, scale 0 to 1; reference N/A');
  assert.equal(await page.locator('.lc-macro-pass-strip').count(),0,'No macro pass strip or news headline inside panel 08');
  assert.doesNotMatch(await page.locator('.lc-candidate-inspector').textContent(),/MACRO FLOW|news_id|pass1|pass2/);

  // Switch backend fixture to broker fill confirmed -> Panel 07 updates data-broker-filled
  fillConfirmed=true;
  await page.locator('.lc-workflow[data-broker-filled="true"]').waitFor({timeout:7000});
  assert.deepEqual(pageErrors,[]);
 }finally{
  await browser?.close();
  await server.close();
 }
});
