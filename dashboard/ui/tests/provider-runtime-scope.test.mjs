import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

const slot=(endpoint,model,scope,consumer)=>(
 {endpoint,model,api_key_set:true,api_key_display:'••••••••••••••••',runtime_scope:scope,runtime_consumer:consumer}
);

test('provider settings UI distinguishes runtime-consumed slots from saved/test-only reasoning and vision fallback slots',async()=>{
 const server=await createServer({
  cacheDir:'node_modules/.vite-provider-scope',
  server:{host:'127.0.0.1',port:0,strictPort:false},
  logLevel:'error',
  plugins:[{name:'provider-scope-fixture',configureServer(s){
   s.middlewares.use(async(req,res,next)=>{
    if(req.url?.split('?')[0]!=='/provider-scope-fixture')return next();
    res.setHeader('Content-Type','text/html');
    const html='<html><body style="background:#080f18"><div id="root"></div>'+
      '<script type="module">import React from "react";'+
      'import {createRoot} from "react-dom/client";'+
      'import {SetupConsole} from "/src/SetupConsole.tsx";'+
      'createRoot(document.getElementById("root")).render(React.createElement(SetupConsole,{owner:true}));'+
      '</script></body></html>';
    res.end(await s.transformIndexHtml(req.url,html));
   });
  }}],
 });
 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage({viewport:{width:1100,height:1400}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  const calls=[];
  const providerSnapshot={
   schema_version:1,saved_at_utc:'2026-12-16T14:00:00+00:00',worker_applied:false,
   worker_applied_note:'Cấu hình đã lưu trên đĩa; worker chưa có xác nhận áp dụng từ tiến trình chạy.',
   roles:{
    decision:{
     primary:slot('https://dec.example/v1','decision-p','RUNTIME_CONSUMED','DECISION_MODEL_*'),
     fallback1:slot('https://dec1.example/v1','decision-fb1','RUNTIME_CONSUMED','DECISION_FALLBACK_MODEL_*'),
     fallback2:slot('https://dec2.example/v1','decision-fb2','RUNTIME_CONSUMED','DECISION_FALLBACK2_MODEL_*'),
    },
    reasoning:{
     primary:slot('https://rea.example/v1','reason-p','SAVED_TEST_ONLY',null),
     fallback1:slot('https://rea1.example/v1','reason-fb1','SAVED_TEST_ONLY',null),
     fallback2:slot('https://rea2.example/v1','reason-fb2','SAVED_TEST_ONLY',null),
    },
    vision:{
     primary:slot('https://vis.example/v1','vision-p','RUNTIME_CONSUMED','FOREX_AI_H1_VISION_*'),
     fallback1:slot('https://vis1.example/v1','vision-fb1','SAVED_TEST_ONLY',null),
     fallback2:slot('https://vis2.example/v1','vision-fb2','SAVED_TEST_ONLY',null),
    },
   },
  };
  const snapshot={
   schema_version:1,
   sections:{
    risk:{status:'AVAILABLE',revision:'b'.repeat(64),fields:{max_risk_per_trade_pct:'1'},descriptions:{}},
    decision:{status:'AVAILABLE',revision:'c'.repeat(64),fields:{},descriptions:{}},
    notifications:{status:'AVAILABLE',revision:'d'.repeat(64),fields:{},descriptions:{}},
    level:{status:'AVAILABLE',revision:'e'.repeat(64),fields:{bands:[]},descriptions:{}},
   },
   secrets:{api_id_set:true,api_hash_set:true,session_present:false},
   readiness:{core_config:'READY',journal:'READY',broker:'NOT_CHECKED',trading:'DISARMED'},
  };
  await page.route('**/api/status',async route=>route.fulfill({json:{infrastructure:'RUNNING',services:[]}}));
  await page.route('**/api/owner/**',async route=>{
   const req=route.request(),path=new URL(req.url()).pathname;
   calls.push({path,method:req.method(),body:req.postDataJSON?.()??null});
   if(path==='/api/owner/setup')return route.fulfill({json:snapshot});
   if(path==='/api/owner/execution-switch')return route.fulfill({json:{
    enabled:false,source:'CONFIG',env_present:false,config_enabled:false,override_present:false,
    override_valid:true,warnings:[],
   }});
   if(path==='/api/owner/providers'&&req.method()==='GET')return route.fulfill({json:providerSnapshot});
   if(path==='/api/owner/providers/test')return route.fulfill({json:{ok:true,result:{
    ok:true,role:'reasoning',slot:'primary',endpoint:'https://rea.example/v1',model:'reason-p',
    status:'PASSED',error_code:null,persisted:false,runtime_scope:'SAVED_TEST_ONLY',
   }}});
   if(path==='/api/owner/telegram-bot')return route.fulfill({json:{
    chat_id:'',bot_token_set:false,bot_token_display:'',ready:false,worker_applied:false,
    worker_applied_note:'Cấu hình đã lưu; worker chưa có xác nhận áp dụng từ tiến trình chạy.',
   }});
   if(path==='/api/owner/services')return route.fulfill({json:{services:[]}});
   return route.fulfill({status:404,json:{error:'NOT_FOUND'}});
  });
  await page.goto(server.resolvedUrls.local[0]+'provider-scope-fixture');
  await page.getByRole('region',{name:'First-run setup and settings'}).waitFor();
  await page.getByRole('button',{name:'MODEL & FALLBACK',exact:true}).click();
  const providers=page.getByRole('region',{name:'Cấu hình Model và Fallback Provider'});
  await providers.getByText('MODEL & FALLBACK PROVIDERS',{exact:true}).waitFor();
  await providers.getByText('Đã lưu · Worker chưa áp dụng').waitFor();
  assert.match(await providers.textContent(),/Chỉ lưu & test.*không có runtime consumer/);

  const decisionCard=providers.locator('.lc-provider-card').filter({hasText:'Decision Model'});
  assert.equal(await decisionCard.locator('.lc-provider-role-runtime.is-runtime').count(),1);
  assert.equal(await decisionCard.locator('.lc-provider-usage[data-runtime-scope="RUNTIME_CONSUMED"]').count(),3);
  assert.equal(await decisionCard.locator('.lc-provider-usage[data-runtime-scope="SAVED_TEST_ONLY"]').count(),0);

  const reasoningCard=providers.locator('.lc-provider-card').filter({hasText:'Reasoning Model'});
  assert.equal(await reasoningCard.locator('.lc-provider-role-runtime.is-saved-only').count(),1);
  assert.match(await reasoningCard.locator('.lc-provider-role-runtime').textContent(),/Chỉ lưu & test — không có runtime consumer/);
  assert.equal(await reasoningCard.locator('.lc-provider-usage[data-runtime-scope="SAVED_TEST_ONLY"]').count(),3);
  assert.equal(await reasoningCard.locator('.lc-provider-usage[data-runtime-scope="RUNTIME_CONSUMED"]').count(),0);
  assert.equal(await providers.getByLabel('Provider reasoning primary Model').inputValue(),'reason-p');
  assert.equal(await providers.getByLabel('Provider reasoning fallback2 Endpoint').inputValue(),'https://rea2.example/v1');
  assert.equal(await providers.getByLabel('Provider reasoning fallback2 API Key').inputValue(),'••••••••••••••••');

  const visionCard=providers.locator('.lc-provider-card').filter({hasText:'Vision Model'});
  assert.match(await visionCard.locator('.lc-provider-role-runtime').textContent(),/Runtime đọc: Model chính · Chỉ lưu & test: Fallback 1, Fallback 2/);
  assert.equal(await visionCard.locator('.lc-provider-usage[data-runtime-scope="RUNTIME_CONSUMED"]').count(),1);
  assert.equal(await visionCard.locator('.lc-provider-usage[data-runtime-scope="SAVED_TEST_ONLY"]').count(),2);
  assert.equal(await providers.getByLabel('Provider vision primary Model').inputValue(),'vision-p');
  assert.equal(await providers.getByLabel('Provider vision fallback1 Model').inputValue(),'vision-fb1');
  assert.equal(await providers.getByLabel('Provider vision fallback2 Model').inputValue(),'vision-fb2');

  await reasoningCard.locator('.lc-provider-slot').first().getByRole('button',{name:'Test API Provider'}).click();
  await reasoningCard.getByText(/Kết nối thử thành công \(reason-p\) · chỉ test, không kích hoạt runtime/).waitFor();
  assert.equal(calls.filter(x=>x.path==='/api/owner/providers'&&x.method==='POST').length,0,'testing does not save or activate providers');
  assert.deepEqual(errors,[]);
 }finally{
  await browser?.close();
  await server.close();
 }
});
