// Real YAML/SQLite API + isolated tick source; never touches production or MT5.
// Focus: owner controls against the real backend path (save, worker ACK, restricted viewer).
import assert from "node:assert/strict";
import {chromium} from "playwright-core";
import {mkdirSync,writeFileSync} from "node:fs";
const base=process.env.FOREX_UI_FIXTURE_URL;
if(!base?.startsWith("http://127.0.0.1:"))throw Error("ISOLATED_LOOPBACK_FIXTURE_REQUIRED");
const out=process.env.FOREX_UI_SCREENSHOT_DIR||"/tmp/forex-controls-browser";
mkdirSync(out,{recursive:true});
const browser=await chromium.launch({headless:true,
 executablePath:process.env.CHROMIUM_BIN||(process.platform==="win32"?"C:/Program Files/Google/Chrome/Application/chrome.exe":undefined)||chromium.executablePath(),
 args:["--no-sandbox","--disable-dev-shm-usage"]});
const evidence={source:"isolated-real-config-api",checks:[],errors:[]};
const openConfig=async page=>{
 await page.getByRole("button",{name:"Owner Controls"}).click();
 await page.getByRole("button",{name:"CONFIG"}).click();
 await page.locator(".lc-strategy-card").first().waitFor();
};
try{
 const page=await browser.newPage({viewport:{width:1440,height:900}});
 const modeOf=async id=>(await (await page.request.get(base+"/fixture/modes")).json())[id];
 const waitMode=async(id,value)=>{
  for(let i=0;i<120;i++){
   if(await modeOf(id)===value)return;
   await new Promise(ok=>setTimeout(ok,250));
  }
  throw Error("MODE_NOT_APPLIED: "+id+" != "+value);
 };
 const profileOf=async id=>(await (await page.request.get(base+"/fixture/profile?instance="+encodeURIComponent(id))).json()).operating_profile;
 const waitProfile=async(id,predicate)=>{
  for(let i=0;i<120;i++){
   const profile=await profileOf(id);
   if(profile&&predicate(profile))return profile;
   await new Promise(ok=>setTimeout(ok,250));
  }
  throw Error("PROFILE_NOT_APPLIED: "+id);
 };
 page.on("pageerror",e=>evidence.errors.push(e.message));
 await page.goto(base);
 await page.waitForFunction(()=>document.querySelectorAll(".lc-pulse-cell").length>=112,null,{timeout:15000});
 await page.waitForFunction(()=>Array.from(document.querySelectorAll(".lc-pulse-cell")).filter(e=>!e.getAttribute("aria-label").includes("unavailable")).length>=12,null,{timeout:15000});
 assert.equal(await page.getByRole("gridcell").count(),await page.locator(".lc-pulse-cell").count());
 assert.ok(await page.locator(".lc-stream-gauge").count()>=2);
 evidence.checks.push("112-cell matrix from real tick history; two measured stream gauges");

 if(process.env.FOREX_UI_VIEWER_ONLY){
  const viewer=await browser.newContext({viewport:{width:1440,height:900}});
  await viewer.addCookies([{name:"fixture_viewer",value:"1",url:base}]);
  const vp=await viewer.newPage();
  await vp.goto(base);
  await vp.waitForFunction(()=>document.querySelectorAll(".lc-pulse-cell").length>=112,null,{timeout:15000});
  await vp.getByRole("button",{name:"Owner Controls"}).click();
  assert.equal(await vp.getByRole("button",{name:"CONFIG"}).isDisabled(),true);
  assert.equal(await vp.getByRole("switch").count(),0);
  evidence.checks.push("authenticated viewer cannot open owner configuration");
  await viewer.close();
 }

 await openConfig(page);
 const modes=await (await page.request.get(base+"/fixture/modes")).json();
 const expectedCards=Object.keys(modes).length;
 assert.ok(expectedCards>=5,"fixture must expose the bundled catalog: "+expectedCards);
 assert.equal(await page.locator(".lc-strategy-card").count(),expectedCards,
  "one owner card per configured instance");
 const id="xauusd_m30_keylevel_breakout";
 const first=page.locator(`[data-strategy-id="${id}"]`);
 await first.waitFor();
 await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-on"),id);
 const button=first.getByRole("switch");
 await button.click();
 await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-pending"),id);
 await waitMode(id,"shadow");
 await page.request.get(base+"/fixture/ack");
 await page.waitForFunction(sid=>!document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-pending"),id);
 await button.click();
 await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-pending"),id);
 await waitMode(id,"trade");
 await page.request.get(base+"/fixture/ack");
 await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-on"),id);
 evidence.checks.push("OFF and ON change real YAML; neon only after worker ACK");

 await first.locator(".lc-strategy-name").click();
 const detail=first.locator(".lc-strategy-detail");
 await detail.waitFor();
 const text=await detail.textContent();
 assert.match(text,/SAVE OPERATING PROFILE/);
 assert.match(text,/STATUS · (PINNED_PACKAGE|BUILT_IN_EXEMPT|NOT PROVIDED|CERTIFIED_FOR_CONTROLLED_USE)/);
 assert.doesNotMatch(text,/PF: N\/A/);
 evidence.checks.push("owner sees Operating Profile editor and evidence-backed certificate status");

 const capsBefore=(await profileOf(id)).caps;
 for(const key of ["max_active_orders","max_risk_per_trade_pct","max_total_open_risk_pct",
  "daily_loss_limit_pct","weekly_loss_limit_pct","max_drawdown_pct"])
  assert.ok(capsBefore[key]!=null,"fixture must seed all six caps: "+key);
 await detail.locator('input[aria-label="Risk per trade"]').fill("1.5");
 const saving=detail.getByRole("button",{name:"SAVE OPERATING PROFILE"}).click();
 const profileAfter=await waitProfile(id,p=>String(p.risk_per_trade_pct)==="1.5");
 const capsAfter=profileAfter.caps;
 for(const key of ["max_active_orders","max_risk_per_trade_pct","max_total_open_risk_pct",
  "daily_loss_limit_pct","weekly_loss_limit_pct","max_drawdown_pct"])
  assert.equal(Number(capsAfter[key]),Number(capsBefore[key]),"hidden cap changed: "+key);
 await page.request.get(base+"/fixture/ack");
 await saving;
 const strategies=await (await page.request.get(base+"/api/strategies")).json();
 const saved=strategies.strategies.find(s=>s.id===id);
 assert.equal(Number(saved?.capital_profile?.operating_profile?.caps?.max_active_orders),Number(capsBefore.max_active_orders));
 assert.equal(Number(saved?.capital_profile?.operating_profile?.risk_per_trade_pct),1.5);
 evidence.checks.push("profile save changes risk per trade and preserves hidden caps after worker ACK");
 await page.screenshot({path:out+"/owner-controls.png"});
 assert.deepEqual(evidence.errors,[]);
 writeFileSync(out+"/evidence.json",JSON.stringify(evidence,null,2));
 console.log(JSON.stringify({passed:true,checks:evidence.checks,out,evidenceErrors:evidence.errors}));
}finally{await browser.close()}
