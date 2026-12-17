import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';

test('first-run Owner UI sends CAS changes and supports explicit MT5 login without leaking passwords elsewhere',async()=>{
 const server=await createServer({
  cacheDir:'node_modules/.vite-setup-v2',
  server:{host:'127.0.0.1',port:0,strictPort:false},
  logLevel:'error',
  plugins:[{name:'setup-v2-fixture',configureServer(s){
   s.middlewares.use(async(req,res,next)=>{
    if(req.url?.split('?')[0]!=='/setup-v2-fixture')return next();
    res.setHeader('Content-Type','text/html');
    const html='<html><body style="background:#080f18"><div id="root"></div>'+
      '<script type="module">import React from "react";'+
      'import {createRoot} from "react-dom/client";'+
      'import {SetupConsole} from "/src/SetupConsole.tsx";'+
      'const owner=new URLSearchParams(location.search).get("viewer")!=="1";'+
      'createRoot(document.getElementById("root")).render(React.createElement(SetupConsole,{owner}));'+
      '</script></body></html>';
    res.end(await s.transformIndexHtml(req.url,html));
   });
  }}],
 });
 let browser;
 try{
  await server.listen();
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});
  const page=await browser.newPage({viewport:{width:680,height:900}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
   const calls=[];
   let rejectBind=false;
   let failSetupReadback=false;
   let failNextSettingsReadback=false;
   let failSwitchOnce=false;
  const fingerprint='a'.repeat(64);
  const snapshot={
   schema_version:1,
   sections:{
    risk:{status:'AVAILABLE',revision:'b'.repeat(64),fields:{max_risk_per_trade_pct:'1',max_total_open_risk_pct:'3',max_active_orders:3,min_margin_reserve_pct:20},descriptions:{}},
    decision:{status:'AVAILABLE',revision:'c'.repeat(64),fields:{enabled:false,model:'deepseek-v4-flash','thinking.enabled':false,'invocation.max_calls_per_day':null,'invocation.max_cost_usd_per_day':null},descriptions:{}},
    notifications:{status:'AVAILABLE',revision:'d'.repeat(64),fields:{notify_user_id:'',notify_channel_id:''},descriptions:{}},
    level:{status:'AVAILABLE',revision:'e'.repeat(64),fields:{bands:[
     {max_level:-6,risk_fraction:'0.005'}, {max_level:-3,risk_fraction:'0.01'},
     {max_level:-1,risk_fraction:'0.02'}, {max_level:28,risk_fraction:'0.03'},
     {max_level:34,risk_fraction:'0.02'}, {max_level:54,risk_fraction:'0.01'},
     {max_level:65,risk_fraction:'0.007'}, {max_level:89,risk_fraction:'0.005'},
     {max_level:null,risk_fraction:'0.002'},
    ]},descriptions:{}},
   },
   secrets:{api_id_set:true,api_hash_set:true,session_present:false},
   readiness:{core_config:'READY',journal:'READY',broker:'NOT_CHECKED',trading:'DISABLED_UNTIL_OWNER_AUTHORIZATION'},
  };
  await page.route('**/api/status',async route=>route.fulfill({json:{
   infrastructure:'RUNNING',services:[
    {name:'dashboard',unit:'forex-ai-dashboard.service',status:'active'},
    {name:'candidate-scan',unit:'forex-ai-candidate-scan.service',status:'inactive'},
   ],
  }}));
  await page.route('**/api/owner/**',async route=>{
   const req=route.request(),path=new URL(req.url()).pathname;
   calls.push({path,method:req.method(),body:req.postDataJSON?.()??null});
   if(path==='/api/owner/steward-config')return route.fulfill({json:{
    source:'forex_ai_steward_control',revision:'f7d57b3ba8b6',config_state:'DEFAULT',
    requested_mode:'SHADOW',applied_mode:'SHADOW',effective_mode:'SHADOW_ONLY',effective_reason:'STEWARD_FAIL_SAFE_SHADOW',
    scanner_ack:{state:'NO_CONFIG',matches_revision:false,revision:null},advisory:{state:'SHADOW_ONLY'},
    evidence:{state:'VALID_SCOPED_REAL_EVIDENCE',source_breakdown:{real_outcomes:52,shadow_outcomes:34}},
    history:{items:[],total:0,page:1,pages:1}
   }});
    if(path==='/api/owner/setup')return failSetupReadback
     ?route.fulfill({status:503,json:{error:'READ_UNAVAILABLE'}}):route.fulfill({json:snapshot});
   if(path==='/api/owner/mt5-preview')return route.fulfill({json:{
    status:'PREVIEW_ONLY',fingerprint,identity:{login:1100,server:'Demo',currency:'USD'},equity:'10000',persisted:false,
   }});
   if(path==='/api/owner/mt5-login')return route.fulfill({json:{ok:true,result:{
    status:'PREVIEW_ONLY',logged_in:true,fingerprint,identity:{login:416681418,server:'Exness-MT5Trial14',currency:'USD'},equity:'10000',persisted:false,
   }}});
   if(path==='/api/owner/settings'){
    if(req.method()==='POST'&&failNextSettingsReadback){failNextSettingsReadback=false;failSetupReadback=true;}
    return route.fulfill({json:{ok:true,result:{status:'SAVED_RELOAD_REQUIRED',requires_restart:['candidate-scan']}}});
   }
    if(path==='/api/owner/mt5-bind')return rejectBind
     ?route.fulfill({status:409,json:{error:'MT5_ACCOUNT_CHANGED',message:'Tài khoản không còn khớp với lần kiểm tra.'}})
     :route.fulfill({json:{ok:true,result:{status:'BOUND_LEVEL0_ANCHORED',v0:'10000',currency:'USD'}}});
    if(path==='/api/owner/mt5-switch'){
     if(failSwitchOnce){failSwitchOnce=false;return route.fulfill({status:503,json:{error:'MT5_SWITCH_OUTCOME_UNVERIFIED'}});}
     failSetupReadback=true;
     return route.fulfill({json:{ok:true,result:{status:'ACCOUNT_SWITCHED_PARTIAL_RESTORE',fingerprint,v0:'10000',currency:'USD',restore_failed_units:['forex-ai-observe.service']}}});
    }
   return route.fulfill({status:404,json:{error:'NOT_FOUND'}});
  });
  await page.goto(server.resolvedUrls.local[0]+'setup-v2-fixture');
  await page.getByRole('region',{name:'First-run setup and settings'}).waitFor();
  const steward=page.getByRole('tab',{name:'Steward',exact:true});
  await steward.click();
  const stewardPanel=page.getByRole('tabpanel',{name:'Steward'});
  await stewardPanel.getByText(/No saved revision needs scanner acknowledgement/).waitFor();
  assert.match(await stewardPanel.textContent(),/52 real.*34 shadow/);
  assert.doesNotMatch(await stewardPanel.textContent(),/does not match current revision|\?|\uFFFD/);
  assert.equal(await stewardPanel.getByRole('combobox',{name:'Steward mode'}).inputValue(),'SHADOW');
  assert.equal(calls.some(c=>c.path==='/api/owner/instance-config'),false);
  await steward.focus();await page.keyboard.press('ArrowLeft');
  assert.equal(await stewardPanel.count(),0);
  await page.getByRole('tab',{name:'Hạ tầng & vận hành'}).click();
  const serviceSection=page.locator('.lc-setup-services');
  await serviceSection.getByText('1/2 active').waitFor();
  assert.equal(await serviceSection.locator('details').getAttribute('open'),null,'services start collapsed');
  await serviceSection.locator('summary').click();
  await serviceSection.getByText('candidate-scan',{exact:true}).waitFor();
  assert.equal(await serviceSection.getByText('dashboard',{exact:true}).count(),1);
  assert.equal(await page.getByText('Console and services operate independently',{exact:false}).count(),0);
  await page.getByRole('tab',{name:'Cài đặt giao dịch & thông báo'}).click();
  const active=page.getByRole('group',{name:'RISK MONITOR'});
  assert.equal(await active.getByText('max_risk_per_trade_pct').count(),0);
  assert.equal(await active.locator('.lc-setup-field-help').count(),0,'help text is not always rendered');
  assert.equal(await active.locator('.lc-setup-help').count(),0,'Risk Monitor has no tooltip or help button');
  assert.equal(await page.locator('[data-help]').count(),0,'no floating help panel exists');
  assert.equal(await active.getByRole('spinbutton',{name:'Max Risk/Trade (%)'}).getAttribute('type'),'number');
  assert.equal(await active.getByRole('spinbutton',{name:'Max Open Risk (%)'}).count(),0,'hidden risk field');
  assert.equal(await active.getByRole('spinbutton',{name:'Max Drawdown (%)'}).count(),0,'hidden risk field');
  const riskInput=active.getByRole('spinbutton',{name:'Max Risk/Trade (%)'});
  const orderInput=active.getByRole('spinbutton',{name:'Max Active Orders'});
  const riskWidth=await riskInput.evaluate(element=>element.getBoundingClientRect().width);
  const orderWidth=await orderInput.evaluate(element=>element.getBoundingClientRect().width);
  assert.ok(riskWidth>=90&&riskWidth<=100, 'risk numeric input remains compact');
  assert.ok(orderWidth>=90&&orderWidth<=100, 'integer input remains compact');
  await riskInput.fill('1.25');
  assert.equal(await riskInput.inputValue(),'1.25');
  await orderInput.fill('10');
  await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/api/owner/settings'&&r.request().method()==='POST'),
   page.getByRole('button',{name:'SAVE CHANGES'}).click(),
  ]);
   await page.getByText('Đã lưu · cần nạp lại cấu hình.').waitFor();
  const save=calls.find(x=>x.path==='/api/owner/settings');
  assert.equal(save.body.section,'risk');
  assert.equal(save.body.expected_revision,'b'.repeat(64));
  assert.deepEqual(save.body.changes,{max_risk_per_trade_pct:'1.25',max_active_orders:10});
  // AI-UI-04: a POST ACK is "saved"; a failed GET readback must not be retried with the
  // same CAS revision. The Owner must reload before saving again.
  failNextSettingsReadback=true;
  await riskInput.fill('1.75');
  await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/api/owner/settings'&&r.request().method()==='POST'),
   page.getByRole('button',{name:'SAVE CHANGES'}).click(),
  ]);
  await page.getByText('Đã lưu cấu hình nhưng chưa đọc lại được. Không gửi lại thay đổi bằng revision cũ.').waitFor();
  assert.equal(await page.getByRole('button',{name:'SAVE CHANGES'}).isDisabled(),true,'stale revision cannot be reused');
  const settingsPostsBeforeRetry=calls.filter(x=>x.path==='/api/owner/settings'&&x.method==='POST').length;
  failSetupReadback=false;
  await page.getByRole('button',{name:'TẢI LẠI CẤU HÌNH'}).click();
  await page.getByText('Đã đọc lại cấu hình.').waitFor();
  assert.equal(await page.getByRole('button',{name:'SAVE CHANGES'}).isDisabled(),false);
  assert.equal(calls.filter(x=>x.path==='/api/owner/settings'&&x.method==='POST').length,settingsPostsBeforeRetry,'readback retry is not a save');
  await page.getByRole('button',{name:'MODEL & FALLBACK',exact:true}).click();
  const providers=page.getByRole('region',{name:'Cấu hình Model và Fallback Provider'});
  await providers.getByText('MODEL & FALLBACK PROVIDERS',{exact:true}).waitFor();
  assert.equal(await page.getByRole('textbox',{name:'Decision Model'}).count(),0,'legacy decision model input removed');
  assert.equal(await page.getByRole('checkbox',{name:'Enable AI Decisions'}).count(),0,'legacy enable toggle removed');
  assert.equal(await page.getByRole('checkbox',{name:'Enable Model Reasoning'}).count(),0,'legacy reasoning toggle removed');
  assert.equal(await page.getByRole('spinbutton',{name:'Max AI Calls / Day'}).count(),0,'legacy call budget removed');
  assert.equal(await page.getByRole('spinbutton',{name:'Max AI Spend / Day'}).count(),0,'legacy spend budget removed');
  assert.equal(await page.getByText('deepseek-v4-flash',{exact:false}).count(),0,'legacy model value not rendered');
  await page.getByRole('button',{name:'LEVEL BANDS',exact:true}).click();
  assert.equal(await page.getByText('Risk is entered as percent:',{exact:false}).count(),0);
  assert.equal(await page.locator('.lc-setup-level-head').count(),1);
  await page.getByRole('button',{name:'ADD LEVEL BAND'}).click();
  await page.getByRole('button',{name:'ADD LEVEL BAND'}).click();
  await page.getByLabel('Level upper bound 10').fill('119');
  await page.getByLabel('Risk percent 10').fill('0.1');
  await page.getByLabel('Risk percent 11').fill('0.05');
  await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/api/owner/settings'&&r.request().method()==='POST'),
   page.getByRole('button',{name:'SAVE CHANGES'}).click(),
  ]);
  await page.waitForFunction(()=>document.querySelectorAll('[role="status"]').length>0);
  const levelSave=calls.findLast(x=>x.path==='/api/owner/settings');
  assert.equal(levelSave.body.section,'level');
  assert.equal(levelSave.body.expected_revision,'e'.repeat(64));
  assert.deepEqual(levelSave.body.changes.bands.slice(-3),[
   {max_level:99,risk_fraction:'0.002'},
   {max_level:119,risk_fraction:'0.001'},
   {max_level:null,risk_fraction:'0.0005'},
  ]);
  await page.getByRole('tab',{name:'Hạ tầng & vận hành'}).click();
  await page.getByRole('textbox',{name:'MT5 Server'}).fill('Exness-MT5Trial14');
  await page.getByRole('textbox',{name:'MT5 Account ID'}).fill('416681418');
  await page.getByLabel('MT5 Password').fill('DemoPass!123');
  await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/api/owner/mt5-login'&&r.request().method()==='POST'),
   page.getByRole('button',{name:'Đăng nhập MT5'}).click(),
  ]);
  await page.getByText(/^Account 416681418/).waitFor();
  assert.equal(await page.getByLabel('MT5 Password').inputValue(),'');
  await page.getByRole('button',{name:'CHECK MT5 ACCOUNT'}).click();
  await page.getByText(/Account 1100/).waitFor();
  assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-bind').length,0);
  assert.equal(await page.getByPlaceholder('BIND ACCOUNT').count(),0);
  await page.getByRole('button',{name:'BIND ACCOUNT'}).click();
  const dialog=page.getByRole('alertdialog',{name:'Confirm MT5 account binding'});
  await dialog.waitFor();
  assert.equal(await dialog.getByText('1100').count(),1);
  assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-bind').length,0);
  await dialog.getByRole('button',{name:'Cancel'}).click();
  await dialog.waitFor({state:'detached'});
  assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-bind').length,0);
  await page.getByRole('button',{name:'BIND ACCOUNT'}).click();
  await dialog.waitFor();
  await page.keyboard.press('Escape');
  await dialog.waitFor({state:'detached'});
  assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-bind').length,0);
  await page.getByRole('button',{name:'BIND ACCOUNT'}).click();
  await dialog.getByRole('button',{name:'Confirm Bind & Anchor Level 0'}).click();
   await page.getByRole('status').filter({hasText:'Đã liên kết MT5 và thiết lập mốc vốn V0 10000 USD'}).waitFor();
  const bind=calls.find(x=>x.path==='/api/owner/mt5-bind');
   assert.deepEqual(bind.body,{expected_fingerprint:fingerprint,confirmation:'BIND ACCOUNT'});
   assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-bind').length,1);

   rejectBind=true;
   await page.getByRole('button',{name:'CHECK MT5 ACCOUNT'}).click();
   await page.getByRole('button',{name:'BIND ACCOUNT'}).click();
   await dialog.getByRole('button',{name:'Confirm Bind & Anchor Level 0'}).click();
   await dialog.getByRole('alert').filter({hasText:'Tài khoản không còn khớp với lần kiểm tra.'}).waitFor();
   const bindErrorCode=dialog.getByText('MT5_ACCOUNT_CHANGED',{exact:true});
   assert.equal(await bindErrorCode.isVisible(),false);
   const bindErrorDetails=dialog.getByText('Chi tiết lỗi',{exact:true});
   await dialog.getByRole('button',{name:'Confirm Bind & Anchor Level 0'}).focus();
   await page.keyboard.press('Tab');
   assert.equal(await bindErrorDetails.evaluate(el=>document.activeElement===el),true);
   await page.keyboard.press('Enter');
   await bindErrorCode.waitFor();
   await dialog.getByRole('button',{name:'Cancel'}).click();

   // AI-UI-02: a lost switch response keeps the durable request id, and a remount replays
   // the same id instead of creating a second journal reset.
   failSwitchOnce=true;
   await page.getByRole('button',{name:'SWITCH ACCOUNT'}).click();
   const switchDialog=page.getByRole('alertdialog',{name:'Confirm MT5 account switch'});
   await switchDialog.waitFor();
   const firstRequestId=(await switchDialog.locator('.lc-setup-request-id code').textContent()).trim();
   assert.match(firstRequestId,/^[A-Za-z0-9][A-Za-z0-9_-]{7,95}$/);
   await switchDialog.getByRole('button',{name:'Xác nhận SWITCH ACCOUNT'}).click();
   await switchDialog.getByRole('alert').filter({hasText:'Chưa xác minh được kết quả chuyển tài khoản'}).waitFor();
   const firstSwitch=calls.filter(x=>x.path==='/api/owner/mt5-switch').at(-1);
   assert.equal(firstSwitch.body.request_id,firstRequestId);
   assert.equal(firstSwitch.body.expected_fingerprint,fingerprint);
   await page.keyboard.press('Escape');
   await switchDialog.waitFor({state:'detached'});
   await page.getByText('Yêu cầu SWITCH ACCOUNT chưa xác nhận cho tài khoản này. Không tạo lần chuyển mới.').waitFor();
   await page.reload();
   await page.getByRole('region',{name:'First-run setup and settings'}).waitFor();
   await page.getByRole('tab',{name:'Hạ tầng & vận hành'}).click();
   await page.getByRole('button',{name:'CHECK MT5 ACCOUNT'}).click();
   await page.getByText(/Account 1100/).waitFor();
   await page.getByText('Yêu cầu SWITCH ACCOUNT chưa xác nhận cho tài khoản này. Không tạo lần chuyển mới.').waitFor();
   await page.getByRole('button',{name:'KIỂM TRA LẠI YÊU CẦU'}).click();
   await switchDialog.waitFor();
   assert.equal((await switchDialog.locator('.lc-setup-request-id code').textContent()).trim(),firstRequestId,'recovery replays the stored id');
   await switchDialog.getByRole('button',{name:'Xác nhận SWITCH ACCOUNT'}).click();
   await page.getByRole('alert').filter({hasText:'Đã đổi tài khoản (V0 10000 USD, DISARMED) nhưng 1 dịch vụ chưa khởi động lại được.'}).waitFor();
   const switchPosts=calls.filter(x=>x.path==='/api/owner/mt5-switch');
   assert.equal(switchPosts.length,2);
   assert.equal(switchPosts[1].body.request_id,firstRequestId,'retry never invents a new request id');
   await page.getByRole('alert').filter({hasText:'Không đọc được trạng thái hiện tại.'}).waitFor();
   const failedUnit=page.getByText('forex-ai-observe.service',{exact:true});
   assert.equal(await failedUnit.isVisible(),false);
   await page.locator('details').filter({has:failedUnit}).locator('summary').click();
   await failedUnit.waitFor();
   failSetupReadback=false;
  snapshot.readiness.trading='CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED';
  await page.reload();
  await page.getByRole('region',{name:'First-run setup and settings'}).waitFor();
  assert.equal(await page.getByRole('spinbutton',{name:'Max Active Orders'}).isDisabled(),true);
  await page.getByRole('button',{name:'SAVE CHANGES'}).click();
  await page.getByRole('alertdialog',{name:'Yêu cầu DISARM'}).waitFor();
  await page.getByRole('button',{name:'Đã hiểu'}).click();
  await page.getByRole('tab',{name:'Hạ tầng & vận hành'}).click();
  await page.getByRole('textbox',{name:'MT5 Server'}).fill('Exness-MT5Trial14');
  await page.getByRole('textbox',{name:'MT5 Account ID'}).fill('416681418');
  await page.getByLabel('MT5 Password').fill('Secret123');
  await page.getByRole('button',{name:'Đăng nhập MT5'}).click();
  await page.getByRole('alertdialog',{name:'Yêu cầu DISARM'}).waitFor();
  await page.getByRole('button',{name:'Đã hiểu'}).click();
  await page.getByRole('button',{name:'CHECK MT5 ACCOUNT'}).click();
  await page.getByRole('button',{name:'BIND ACCOUNT'}).click();
  await page.getByRole('alertdialog',{name:'Yêu cầu DISARM'}).waitFor();
  await page.getByRole('button',{name:'Đã hiểu'}).click();
  assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-login').length,1);
   assert.equal(calls.filter(x=>x.path==='/api/owner/mt5-bind').length,2);
  assert.equal(calls.filter(x=>x.path!=='/api/owner/mt5-login').some(x=>JSON.stringify(x.body??{}).includes('password')),false);
  assert.deepEqual(errors,[]);
  await page.goto(server.resolvedUrls.local[0]+'setup-v2-fixture?viewer=1');
  assert.equal(await page.getByText('Owner authentication required for First-Run Setup and Settings.').count(),1);
  assert.equal(await page.getByRole('button',{name:'SAVE CHANGES'}).count(),0);
 }finally{await browser?.close();await server.close();}
});
