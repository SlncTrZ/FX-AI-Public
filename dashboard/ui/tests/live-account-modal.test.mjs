import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {chromium} from 'playwright-core';
import {readFileSync} from 'node:fs';
test('balance consolidates the account PnL values with explicit units and truthful live gating',()=>{
 const source=readFileSync(new URL('../src/LiveCockpit.tsx',import.meta.url),'utf8');
 assert.match(source,/function AccountSummary\(/,'compact account summary is missing');
 assert.doesNotMatch(source,/<Card label="REALIZED PnL|<Card label="FLOATING PnL/);
});

test('fresh zero tick metrics remain active without stale prose in panel 02',()=>{
 const source=readFileSync(new URL('../src/LiveCockpit.tsx',import.meta.url),'utf8');
 for(const key of ['bull','momentum','volatility'])assert.ok(source.includes(`active={tickLive&&signal.${key}!=null}`),`${key} zero must stay active`);
 assert.ok(!source.includes('TICKS STALE'));
});
const fixture=`<html><body style="margin:0;background:#080711"><div id="root" class="lc-root" style="display:block;height:auto;padding:16px"></div><script type="module">
import React from 'react';import {createRoot} from 'react-dom/client';
import {ConfigDialog,AccountSummary,Gauge} from '/src/LiveCockpit.tsx';import {DEFAULT_UI_CONFIG} from '/src/ui-config.ts';import '/src/live-cockpit.css';
const liveStatus={account:{financial_state:'LIVE',financials:{balance:1234,equity:1230,currency:'USC',base_v0:1000,level:2},identity:{currency:'USC'}},metrics:{realized_pnl_utc_day:12.5,realized_pnl_session:42,floating_pnl:-4}};
function Fixture(){const [open,setOpen]=React.useState(false);return React.createElement(React.Fragment,null,React.createElement('button',{onClick:()=>setOpen(true)},'Open equity'),React.createElement('section',{className:'lc-finance',style:{height:132}},React.createElement(AccountSummary,{status:liveStatus,onClick:()=>setOpen(true)})),React.createElement('div',{id:'missing'},React.createElement(AccountSummary,{status:{...liveStatus,account:{...liveStatus.account,financial_state:'STALE'}},onClick:()=>setOpen(true)})),React.createElement('div',{id:'zero-gauges',style:{width:320}},['MOMENTUM','VOLATILITY'].map(name=>React.createElement(Gauge,{key:name,name,value:0,active:true,subtitle:'LIVE TICKS',config:DEFAULT_UI_CONFIG}))),open&&React.createElement(ConfigDialog,{onClose:()=>setOpen(false),onResetComplete:()=>{},status:{account:{financials:{balance:1234,equity:1230},identity:{currency:'USC'}},health:{reasons:[]}},readiness:null,detailData:null,owner:false,config:DEFAULT_UI_CONFIG,initialTab:'equity'}))}
createRoot(document.getElementById('root')).render(React.createElement(Fixture));</script></body></html>`;
test('equity modal dismisses only backdrop clicks, traps focus and restores its opener',async()=>{
 const server=await createServer({cacheDir:'node_modules/.vite-account-modal-test',server:{host:'127.0.0.1',port:5196,strictPort:true},logLevel:'error',plugins:[{name:'account-fixture',transform(code,id){if(id.endsWith('/LiveCockpit.tsx'))return code+'\nexport {ConfigDialog,AccountSummary,Gauge};';},configureServer(s){s.middlewares.use(async(req,res,next)=>{if(req.url!=='/account-fixture')return next();res.setHeader('Content-Type','text/html');res.end(await s.transformIndexHtml(req.url,fixture))})}}]});
 let browser;try{await server.listen();browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':'/usr/bin/chromium')});const page=await browser.newPage({viewport:{width:1440,height:900}});const errors=[];let mutations=0;page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(!['GET','HEAD'].includes(r.method()))mutations++});await page.route('**/api/**',r=>r.fulfill({json:{source:'fixture',points:[],trades:[],count_points:0,count_trades:0}}));
 await page.goto(server.resolvedUrls.local[0]+'account-fixture');const opener=page.getByRole('button',{name:'Open equity'});await opener.click();const dialog=page.getByRole('dialog');await dialog.waitFor();await dialog.locator('.lc-panel-title').click();assert.equal(await dialog.count(),1);await page.locator('.lc-overlay').click({position:{x:4,y:4}});assert.equal(await dialog.count(),0);assert.equal(await opener.evaluate(e=>e===document.activeElement),true);
 for(let cycle=0;cycle<4;cycle++){
  await opener.click();
  assert.equal(await dialog.evaluate(e=>e.contains(document.activeElement)),true);
  await page.keyboard.press('Shift+Tab');
  assert.equal(await dialog.evaluate(e=>e.contains(document.activeElement)),true);
  // A data refresh can disable the focused control between key presses.
  await dialog.evaluate(async e=>{
   const button=e.querySelector('button:not(:disabled)');
   button.focus();button.disabled=true;
   await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  });
  assert.equal(await dialog.evaluate(e=>e.contains(document.activeElement)&&!document.activeElement.matches(':disabled')),true);
  await page.keyboard.press('Escape');
  assert.equal(await dialog.count(),0);
  assert.equal(await opener.evaluate(e=>e===document.activeElement),true);
 }
 await opener.click();await dialog.getByRole('button',{name:'Close',exact:true}).click();assert.equal(await dialog.count(),0);
 const account=page.locator('.lc-finance .lc-account-summary');assert.match(await account.textContent(),/1,234.00 USC/);assert.match(await account.textContent(),/12.50 USC/);assert.match(await account.textContent(),/42.00 USC/);assert.match(await account.textContent(),/-4.00 USC/);assert.doesNotMatch(await page.locator('#missing').textContent(),/1,234|42.00|12.50|-4.00/);
 for(const width of [1440,768,390]){await page.setViewportSize({width,height:900});assert.equal(await account.evaluate(e=>e.scrollWidth>e.clientWidth),false);assert.equal(await account.locator('.lc-account-pnl').evaluate(e=>{const r=e.getBoundingClientRect(),p=e.closest('.lc-account-summary').getBoundingClientRect();return r.bottom<=p.bottom&&r.top>=p.top}),true);assert.ok(await account.evaluate(e=>e.getBoundingClientRect().height)<=132);}
 await page.setViewportSize({width:1440,height:900});await account.focus();await page.keyboard.press('Enter');assert.equal(await dialog.count(),1);await page.keyboard.press('Escape');assert.equal(await account.evaluate(e=>e===document.activeElement),true);
 assert.equal(await page.locator('#zero-gauges .is-active').count(),2);assert.equal(await page.locator('#zero-gauges b').allTextContents().then(v=>v.every(x=>x==='0.00')),true);
 if(process.env.ZERO_GAUGES_SCREENSHOT)await page.locator('#zero-gauges').screenshot({path:process.env.ZERO_GAUGES_SCREENSHOT});
 if(process.env.ACCOUNT_SUMMARY_SCREENSHOT)await account.screenshot({path:process.env.ACCOUNT_SUMMARY_SCREENSHOT});
 if(process.env.ACCOUNT_MODAL_SCREENSHOT){await opener.click();await page.screenshot({path:process.env.ACCOUNT_MODAL_SCREENSHOT});}
 assert.equal(mutations,0);assert.deepEqual(errors,[]);
 }finally{await browser?.close();await server.close()}
});
