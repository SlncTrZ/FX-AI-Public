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

 // Keep owner authentication and all control wiring on the real fixture.
 // Supply two synthetic display-only history pages; no mutations by this route.
 const historyRequests=[];
 await page.route("**/api/owner/steward-config?*",async route=>{
  const response=await route.fetch();
  if(!response.ok())return route.fulfill({response});
  const requestedPage=Number(new URL(route.request().url()).searchParams.get("page"));
  historyRequests.push(route.request().method());
  const history={
   page:requestedPage,pages:2,total:2,
   items:[{
    at_utc:"2026-12-16T09:30:00Z",strategy_id:`history-fixture-${requestedPage}`,
    symbol:"XAUUSD",regime:"UP",session:"ASIA",evidence_count:3,
    evidence_origin:{real:0,shadow:3},recommendation:"NO_CHANGE",reason:"FIXTURE",
    admission_change:"NOT_APPLIED"
   }]
  };
  await route.fulfill({response,json:{...(await response.json()),history}});
 });
 await openConfig(page);
 assert.equal(await page.getByRole('button',{name:'View Steward history'}).count(),0);
 await page.getByRole('button',{name:'FIRST RUN & SETTINGS'}).click();
 await page.getByRole('tab',{name:'Steward',exact:true}).click();
 const historyOpener=page.getByRole("button",{name:"View Steward history"});
 const historyPanel=page.getByRole("dialog",{name:"Steward history"});
 await historyOpener.focus();
 assert.equal(await historyPanel.count(),0);
 await page.keyboard.press("Enter");
 await historyPanel.waitFor();
 const historyClose=historyPanel.getByRole("button",{name:"Close history"});
 assert.equal(await historyClose.evaluate(node=>node===document.activeElement),true);
 assert.equal(await historyPanel.getByRole("combobox").count(),0);
 await historyPanel.getByText(/history-fixture-1/).waitFor();
 await historyPanel.getByRole("button",{name:"Next page"}).click();
 await historyPanel.getByText(/history-fixture-2/).waitFor();
 await page.keyboard.press("Escape");
 await historyPanel.waitFor({state:"hidden"});
 await page.waitForFunction(()=>document.activeElement?.textContent==="View Steward history");
 await page.keyboard.press("Enter");
 await historyPanel.waitFor();
 await historyClose.click();
 await historyPanel.waitFor({state:"hidden"});
 await page.waitForFunction(()=>document.activeElement?.textContent==="View Steward history");
 assert.ok(historyRequests.length>=2);
 assert.deepEqual([...new Set(historyRequests)],["GET"]);
 evidence.checks.push("Steward dialog opens with keyboard, keeps history read-only and paged, closes with Escape or button, returns focus");
 await page.getByRole('button',{name:'STRATEGIES',exact:true}).click();
 await page.locator('.lc-strategy-card').first().waitFor();
 const modes=await (await page.request.get(base+"/fixture/modes")).json();
 const expectedCards=Object.keys(modes).length;
 assert.ok(expectedCards>=3,"fixture must expose the bundled catalog: "+expectedCards);
 assert.equal(await page.locator(".lc-strategy-card").count(),expectedCards,
  "one owner card per configured instance");
 const id="xauusd_m5_macro_fundamental_event";
  const first=page.locator(`[data-strategy-id="${id}"]`);
  await first.waitFor();
  const expectedRelease=process.env.FOREX_UI_EXPECT_RELEASE_ID;
  if(expectedRelease){
   const release=await (await page.request.get(base+"/api/release")).json();
   assert.equal(release.release_id,expectedRelease);
   assert.match(release.bundle_fingerprint,/^[a-f0-9]{64}$/);
   const stamp=await (await page.request.get(base+"/fixture/ui-stamp")).json();
   assert.equal(stamp.release_id,expectedRelease);
   await page.locator(".lc-logo").getByText(`LIVE TRADING COCKPIT · ${expectedRelease.split(":")[0]}`,{exact:true}).waitFor();
   const probe=async releaseId=>page.request.post(base+"/api/strategy-mode",{
    headers:{"Origin":base,"X-Forex-AI-Action":"operator-v1","X-Forex-AI-Release":releaseId},data:{}});
   const wrong=await probe("unexpected-release");
   assert.equal(wrong.status(),409);
   assert.equal((await wrong.json()).error,"RELEASE_MISMATCH_RELOAD_REQUIRED");
   await page.request.get(base+"/fixture/fence?active=1");
   try{
    const blocked=await probe(expectedRelease);
    assert.equal(blocked.status(),503);
    assert.equal((await blocked.json()).error,"RELEASE_CUTOVER_IN_PROGRESS");
   }finally{await page.request.get(base+"/fixture/fence?active=0");}
   evidence.release_id=release.release_id;
   evidence.bundle_fingerprint=release.bundle_fingerprint;
   evidence.ui_source_sha256=stamp.source_sha256;
   evidence.checks.push("verified release UI and real backend reject stale release and active cutover fence");
  }
 await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-on"),id);
 const button=first.getByRole("switch");
 // Polling may observe the new YAML before the POST finishes. Do not
 // issue a second CAS until the first request confirms both worker ACKs.
 const toggleAndVerify=async mode=>{
  const [response]=await Promise.all([
   page.waitForResponse(r=>r.url()===base+"/api/strategy-mode"&&r.request().method()==="POST",{timeout:35000}),
   (async()=>{
    await button.click();
    await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-pending"),id);
    await waitMode(id,mode);
    assert.equal((await page.request.get(base+"/fixture/ack")).status(),200);
   })(),
  ]);
  const body=await response.json();
  assert.equal(response.status(),200,body.error);
  assert.equal(body.ok,true);
  assert.equal(body.result.ack_verified,true);
  assert.equal(body.result.applied,true);
  assert.equal(body.result.applied_revision,body.result.revision);
  for(const worker of ["candidate_scanner","execution_worker"]){
   assert.equal(body.result.workers[worker].applied,true);
   assert.equal(body.result.workers[worker].revision,body.result.revision);
   assert.equal(body.result.reload_notified[worker],false);
  }
  assert.equal(body.result.strategies.find(s=>s.id===id)?.desired_mode,mode);
 };
 await toggleAndVerify("shadow");
 await page.waitForFunction(sid=>!document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-pending")&&document.querySelector(`[data-strategy-id="${sid}"] [role="switch"]`)?.getAttribute("aria-checked")==="false",id);
 await toggleAndVerify("trade");
 await page.waitForFunction(sid=>document.querySelector(`[data-strategy-id="${sid}"]`)?.classList.contains("is-on"),id);
 evidence.checks.push("OFF and ON persist real YAML; POST confirms both fixture worker ACKs and matching revision");

 await first.locator(".lc-strategy-name").click();
 const detail=first.locator(".lc-strategy-detail");
 await detail.waitFor();
 const text=await detail.textContent();
 assert.match(text,/Risk tính lot lấy từ Max Risk\/Trade/);
  assert.match(text,/Trạng thái · Gói đã xác minh phiên bản/);
 assert.doesNotMatch(text,/PF: N\/A/);
 evidence.checks.push("owner sees the account sizing authority and evidence-backed package status");

 const capsBefore=(await profileOf(id)).caps;
 for(const key of ["max_active_orders","max_risk_per_trade_pct","max_total_open_risk_pct",
  "daily_loss_limit_pct","weekly_loss_limit_pct","max_drawdown_pct"])
  assert.ok(capsBefore[key]!=null,"fixture must seed all six caps: "+key);
 assert.equal(await detail.locator('input[aria-label="Risk per trade"]').count(),0);
 assert.equal(await detail.getByRole("button",{name:"SAVE OPERATING PROFILE"}).count(),0);
 const strategies=await (await page.request.get(base+"/api/strategies")).json();
 const saved=strategies.strategies.find(s=>s.id===id);
 assert.equal(Number(saved?.capital_profile?.operating_profile?.caps?.max_active_orders),Number(capsBefore.max_active_orders));
 assert.equal(saved?.capital_profile?.owner_sizing_budget,true);
 evidence.checks.push("account-controlled sizing hides the obsolete instance input and preserves stored caps");
 const receiptName=process.env.FOREX_UI_VIEWER_ONLY?"owner-controls-with-viewer":"owner-controls";
 await page.screenshot({path:`${out}/${receiptName}.png`});
 assert.deepEqual(evidence.errors,[]);
 writeFileSync(`${out}/${receiptName}.json`,JSON.stringify(evidence,null,2));
 console.log(JSON.stringify({passed:true,...evidence,out}));
}finally{await browser.close()}
