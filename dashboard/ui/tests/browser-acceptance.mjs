// Isolated, ephemeral UI-02 mock. No production endpoint or broker is contacted.
import assert from "node:assert/strict";
import {randomBytes} from "node:crypto";
import {createServer} from "node:http";
import {readFileSync,existsSync} from "node:fs";
import {resolve,extname,sep} from "node:path";
import {chromium} from "playwright-core";

const dist=resolve(import.meta.dirname,"../dist");
assert.ok(existsSync(resolve(dist,"index.html")),"npm run build is required");
const user="fixture-viewer";
const secret=randomBytes(24).toString("hex"); // In memory only; never log.
const token=randomBytes(32).toString("hex");
const quote=(symbol,id)=>({id,type:"tick",symbol,bid:102+(id%29)*.01,ask:102.1+(id%29)*.01,spread:.1,
 broker_time_ms:Date.now()-740,received_ms:Date.now()-343,age_at_receive_ms:397});
const status=()=>({
 observed_at:new Date().toISOString(),infrastructure:"HEALTHY",
 account:{type:"DEMO",bound:true,age_seconds:0,h1_age_seconds:0,financials:{balance:1000,equity:1000,currency:"USD"},financial_state:"LIVE"},
 control:{armed:false,kill_switch:false,execution_enabled:false,entries_allowed_by_control:false,reason:"DISARMED",expiry:null},
 health:{healthy:true,heartbeat_age_seconds:1,db_integrity:"ok",unresolved_intents:0,reasons:[]},
 metrics:{uncertain_orders:0,external_positions:0,audit_24h:0,floating_pnl:0,realized_pnl_utc_day:0},
 ticks:{stream_state:"CONNECTED",last_poll_ms:Date.now(),last_received_ms:Date.now(),overflows:0,quotes:[],symbols:["BTCUSDm","XAUUSDm","EURUSDm"]},
 services:[],release:{version:"v0.0.20"}
});
const regimes=()=>({source:"forex_ai_regime_audit",generated_at:new Date().toISOString(),
 regimes:["BTCUSDm","XAUUSDm","EURUSDm"].map(symbol=>({
 symbol,regime:"DOWNTREND",quant_regime:"DOWNTREND",model_regime:"DOWNTREND",
 confidence:.94,choice_probability:.88,reason_code:"REGIME_CONFIRMED",
 closed_h1_utc:new Date().toISOString(),observed_at:new Date().toISOString(),
 model_fingerprint:"fixture-model-fingerprint",feature_fingerprint:"fixture",
 latency_ms:10,age_seconds:0,h1_age_seconds:0,policy_version:"fixture",d3_state:"REVIEWED",
 d3_observation_only:true,confirmed_for_trading:false,
 market_state:symbol==="XAUUSDm"?"OFF_SESSION":"ACTIVE"
 }))});
const mime={".js":"application/javascript",".css":"text/css",".html":"text/html",".json":"application/json",".png":"image/png"};
const wallIds=["RSI","EMA","ADX","VOL","ST","SQZ","ENG","PIN","DOJ","STAR","INS","BOS","SWP","FVG"];
const wallResponse=()=>({
 source:"forex_ai_signal_wall_audit",policy_version:"signal-wall-v1",
 generated_at:new Date().toISOString(),diagnostic_only:true,
 columns:wallIds.map(id=>({id,description:id})),
 walls:["BTCUSDm","XAUUSDm","EURUSDm"].map(symbol=>{
  const stale=symbol==="BTCUSDm",observed_at=new Date().toISOString();
  return {symbol,observed_at,age_seconds:1,market_state:stale?"STALE":"ACTIVE",
   diagnostic_only:true,review:null,timeframes:["M1","M5","M15","H1"].map(timeframe=>({
    timeframe,cells:wallIds.map((indicator,i)=>({
     indicator,state:stale?"STALE":i===0?"BULL":"NEUTRAL",
     value:null,rule:"verified closed bar",closed_utc:stale?null:observed_at,pattern_present:false
    }))
   }))};
 })
});
const observedGraph=Array.from({length:450},(_,i)=>({
 id:"fixture-news-"+i,kind:"news",symbol:"BTCUSDm",side:null,state:"REVIEWED",
 strength:.7,occurred_at:"2026-10-01T00:00:00Z",candidate_id:null,strategy_id:null,
 label:"synthetic audited fixture",provenance:"D3_NEWS_RELEVANCE"
}));
const strategyRevision=randomBytes(32).toString("hex");
const strategies=()=>({source:"active_strategy_config",revision:strategyRevision,
 saved_revision:strategyRevision,applied_revision:strategyRevision,applied:true,compatible:true,
 workers:[],instance_fingerprints:{},observed_at:new Date().toISOString(),
 armed:false,entries_allowed_by_control:false,strategies:[]});
function mock({viewer,capFailure=false,heavyGraph=false}){
 let streams=0,controls=0,research=[],controlRequests=[],strategyEvidence=true,autoUpdateEnabled=false,autoUpdateFailure=false;
 let closeAllPosts=[];
 let release=JSON.parse(readFileSync(resolve(dist,"build-integrity.json"),"utf8")).release_id;
 let runtimeConfig=JSON.parse(readFileSync(resolve(dist,"assets/configUI.json"),"utf8"));
 const clients=new Set(),orbitalClients=new Set();
 const server=createServer((req,res)=>{
  const path=new URL(req.url,"http://localhost").pathname;
  const authorized=!viewer||req.headers.cookie?.split(";").some(x=>x.trim()==="fixture_session="+token);
  const send=(code,body,type="application/json",headers={})=>{
   res.writeHead(code,{"Content-Type":type,"Cache-Control":"no-store",...headers});
   res.end(Buffer.isBuffer(body)||typeof body==="string"?body:JSON.stringify(body));
  };
  if(path==="/lan/login"&&req.method==="GET")
   return send(200,"<!doctype html><form method='post' action='/lan/login'><input name='username'><input name='password' type='password'><button>UNLOCK VIEWER</button></form>","text/html");
  if(path==="/lan/login"&&req.method==="POST"){
   let body="";
   req.on("data",buf=>{if(body.length<1000)body+=buf.toString()});
   req.on("end",()=>{
    const form=new URLSearchParams(body);
    if(form.get("username")!==user||form.get("password")!==secret)return send(401,{error:"LOGIN_REJECTED"});
    res.writeHead(303,{Location:"/","Set-Cookie":"fixture_session="+token+"; HttpOnly; SameSite=Strict; Path=/"});
    res.end();
   });return;
  }
  if(path==="/lan/logout"&&req.method==="POST")
   return send(200,{ok:true},"application/json",{"Set-Cookie":"fixture_session=; Max-Age=0; Path=/"});
  if(!authorized){
   if(path==="/"){res.writeHead(303,{Location:"/lan/login"});res.end();return;}
   if(path.startsWith("/assets/"))return send(401,{error:"LOGIN_REQUIRED"});
   return send(401,{error:"LOGIN_REQUIRED"});
  }
   if(path==="/api/owner/close-all"){
    if(viewer)return send(403,{error:"OWNER_REQUIRED"});
    if(req.method==="GET")return send(200,{account:{login:"1234",server:"Fixture",currency:"USD"},count:2,snapshot:strategyRevision});
    let body="";
    req.on("data",data=>body+=data);
    req.on("end",()=>{
     closeAllPosts.push(JSON.parse(body));
     send(200,{ok:true,result:{status:"INCOMPLETE",requested_count:2,closed_count:1,remaining:["41"],positions:[
      {ticket:"40",symbol:"XAUUSDm",status:"CLOSED_VERIFIED"},{ticket:"41",symbol:"BTCUSDm",status:"UNVERIFIED"},
     ]}});
    });return;
   }
   if(path==="/api/equity-history")return send(200,{trades:[],trade_history:{state:"AVAILABLE"}});
   if(path.startsWith("/api/control/")){
   controls++;let body="";
   req.on("data",buf=>{body+=buf.toString()});
   req.on("end",()=>{
    controlRequests.push({path,method:req.method,body:JSON.parse(body||"{}")});
    return viewer?send(405,{error:"LAN_READ_ONLY"}):send(200,{ok:false,error:"FIXTURE_CONTROL_REJECTED"});
   });return;
  }
  if(path==="/api/owner/auto-update"){
   if(viewer)return send(403,{error:"VIEWER_READ_ONLY"});
   if(req.method==="GET")return send(200,{supported:true,edition:"public",repository:"SlncTrZ/FX-AI-Public",requires_token:false,active_tag:"v0.3.14",enabled:autoUpdateEnabled,updating_now:false,can_enable:true,blockers:[],schedule:"Sun 03:00 Asia/Ho_Chi_Minh",token_configured:false,unit_provisioned:true,demo_only:true});
   let body="";
   req.on("data",buf=>{body+=buf.toString()});
   req.on("end",()=>{
    const parsed=JSON.parse(body||"{}");
    if(parsed.action==="run_now"){
     if(autoUpdateFailure)return send(409,{ok:false,error:"AUTH_TOKEN_MISSING",message:"Không tìm thấy token trong cấu hình."});
     return send(200,{ok:true,result:{status:"UP_TO_DATE",latest_tag:"v0.3.14",update_available:false,supported:true,edition:"public",repository:"SlncTrZ/FX-AI-Public",requires_token:false,active_tag:"v0.3.14",enabled:autoUpdateEnabled,updating_now:false,can_enable:true,blockers:[],schedule:"Sun 03:00 Asia/Ho_Chi_Minh",token_configured:false,unit_provisioned:true,demo_only:true}});
    }
    autoUpdateEnabled=Boolean(parsed.enabled);
    return send(200,{ok:true,result:{status:"APPLIED",supported:true,edition:"public",repository:"SlncTrZ/FX-AI-Public",requires_token:false,active_tag:"v0.3.14",enabled:autoUpdateEnabled,updating_now:false,can_enable:true,blockers:[],schedule:"Sun 03:00 Asia/Ho_Chi_Minh",token_configured:false,unit_provisioned:true,demo_only:true}});
   });return;
  }
  if(path==="/api/strategies")return strategyEvidence?send(200,strategies()):send(200,{source:"active_strategy_config",observed_at:new Date().toISOString(),strategies:[]});
   if(path==="/api/execution-readiness")return send(200,{permission_ready:true,reasons:[]});
   if(path==="/api/economic-calendar")return send(200,{state:"STALE",updated_at_utc:"2026-12-10T00:00:00Z",
    coverage_end_utc:"2026-12-11T00:00:00Z",pre_minutes:15,post_minutes:15,upcoming:[]});
   if(path==="/api/graph"||path==="/api/orders")return send(200,{});
   if(path==="/api/preflight")return send(200,{account_type:"DEMO",ready:true,reasons:[]});
  if(path==="/api/lan-capabilities")return capFailure?send(503,{error:"CAPABILITY_UNAVAILABLE"}):viewer?
   send(200,{scope:"viewer",control_actions:false}):send(404,{error:"NOT_FOUND"});
  if(path==="/assets/configUI.json")return send(200,runtimeConfig);
  if(path==="/api/research-events"){const since=Number(new URL(req.url,"http://localhost").searchParams.get("since")||0);return send(200,{source:"forex_ai_research_events",cursor:Number(research.at(-1)?.id||since),events:research.filter(e=>Number(e.id)>since)});}
  if(path==="/api/status")return send(200,status());
  if(path==="/api/release")return send(200,{release_id:release});
  if(path==="/api/regimes")return send(200,regimes());
  if(path==="/api/condition-confluence")return send(200,{source:"forex_ai_condition_confluence",observations:["BTCUSDm","XAUUSDm","EURUSDm"].map(symbol=>({symbol,score:60,side:"BUY",strategy_count:1,observed_at:new Date().toISOString()}))});
  if(path==="/api/confluence")return send(200,{decisions:[]});
  if(path==="/api/news")return send(200,{news:[],thresholds:{dismiss:.4,meteor:.7},diagnostic_only:true});
  if(path==="/api/signal-wall")return send(200,wallResponse());
  if(path==="/api/shadow-scores")return send(200,{scores:[],diagnostic_only:true});
  if(path==="/api/orbital")return send(200,{source:"forex_ai_orbital_audit",nodes:heavyGraph?observedGraph:[],diagnostic_only:true});
  if(path==="/api/stream/ticks"||path==="/api/stream/orbital"){
   res.writeHead(200,{"Content-Type":"text/event-stream","Cache-Control":"no-cache","Connection":"keep-alive"});
   clients.add(res);res.on("close",()=>{clients.delete(res);orbitalClients.delete(res)});
   if(path.endsWith("/orbital"))orbitalClients.add(res);
   if(path.endsWith("/ticks")){
    streams++;
    res.write("event: snapshot\ndata: "+JSON.stringify({stream_state:"CONNECTED",quotes:[quote("BTCUSDm",streams)]})+"\n\n");
    let sequence=streams*100000;
    const ticks=setInterval(()=>{if(!res.writableEnded)for(const symbol of ["BTCUSDm","XAUUSDm","EURUSDm"])res.write("event: tick\ndata: "+JSON.stringify(quote(symbol,++sequence))+"\n\n")},100);
    res.on("close",()=>clearInterval(ticks));

    if(streams===1)setTimeout(()=>{if(!res.writableEnded)res.destroy()},500);
   }else res.write("event: orbital\ndata: "+JSON.stringify({source:"forex_ai_orbital_audit",nodes:heavyGraph?observedGraph:[]})+"\n\n");
   return;
  }
  if(path==="/"||path==="/app"||path.startsWith("/assets/")){
   const rel=path==="/"||path==="/app"?"index.html":path.slice(1);
   const full=resolve(dist,rel);
   if(full!==resolve(dist,"index.html")&&!full.startsWith(dist+sep))return send(404,{error:"INVALID_PATH"});
   try{return send(200,readFileSync(full),mime[extname(full)]||"application/octet-stream")}
   catch{return send(404,{error:"NOT_FOUND"})}
  }
  return send(404,{error:"NOT_FOUND"});
 });
 return {server,streams:()=>streams,controls:()=>controls,controlRequests:()=>controlRequests,closeAllPosts:()=>closeAllPosts,
  setStrategyEvidence:value=>{strategyEvidence=value},setRelease:value=>{release=value},setAutoUpdateFailure:value=>{autoUpdateFailure=value},
  emitResearch:e=>{research.push(e)},currentConfig:()=>runtimeConfig,updateConfig:v=>{runtimeConfig=v},
  emitOrbital:nodes=>{for(const c of orbitalClients)if(!c.writableEnded)c.write("event: orbital\ndata: "+JSON.stringify({source:"forex_ai_orbital_audit",nodes})+"\n\n")},
  close:()=>{for(const c of clients)c.destroy();server.close()}};
}
async function start(f){
 await new Promise((ok,bad)=>f.server.once("error",bad).listen(0,"127.0.0.1",ok));
 return "http://127.0.0.1:"+f.server.address().port;
}

const viewer=mock({viewer:true}),owner=mock({viewer:false}),unverified=mock({viewer:false,capFailure:true});
let browser;
try{
 const viewerURL=await start(viewer),ownerURL=await start(owner),unverifiedURL=await start(unverified);
 browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_BIN||(process.platform==='win32'?'C:/Program Files/Google/Chrome/Application/chrome.exe':(existsSync("/usr/bin/chromium")?"/usr/bin/chromium":chromium.executablePath())),args:["--no-sandbox","--disable-dev-shm-usage"]});
 const ctx=await browser.newContext({viewport:{width:1440,height:900}});
 assert.equal((await ctx.request.get(viewerURL+"/api/status")).status(),401);
 const page=await ctx.newPage(),errors=[];
 await page.addInitScript(()=>{Date.prototype.getUTCDay=()=>1;});
 page.on("pageerror",e=>errors.push(e.message));
 await page.goto(viewerURL);
 await page.locator("input[name=username]").fill(user);
 await page.locator("input[name=password]").fill(secret);
 await page.getByRole("button",{name:"UNLOCK VIEWER"}).click();
 await page.locator(".lc-root").waitFor();
 assert.equal(await page.title(),"FX-AI");
 const favicon=await page.locator('link[rel="icon"]').getAttribute("href");
 assert.match(favicon,/^\/assets\/fx-ai-logo-.+\.png$/);
 const faviconResponse=await ctx.request.get(new URL(favicon,viewerURL).href);
 assert.equal(faviconResponse.status(),200);
 assert.equal(faviconResponse.headers()["content-type"],"image/png");
 await page.waitForFunction(()=>document.querySelector(".lc-logo-mark")?.naturalWidth===128);
 assert.equal(new URL(await page.locator(".lc-logo-mark").getAttribute("src"),viewerURL).pathname,favicon);
 const openControls=async(page)=>{
  await page.getByRole("button",{name:"Owner Controls",exact:true}).click();
  return page.getByRole("dialog",{name:"09 / OWNER CONTROLS"});
 };
 const viewerControls=await openControls(page);
 for(const label of ["ARM","DISARM","KILL","Scheduled Auto Update","Update Now"])assert.equal(await viewerControls.getByRole("button",{name:label,exact:true}).isDisabled(),true);
 await page.keyboard.press("Escape");
 await viewerControls.waitFor({state:"hidden"});
 await page.getByTitle("Open Equity & Trades").click();
 const viewerEquity=page.getByRole("dialog",{name:"System Configuration"});
 await viewerEquity.getByRole("button",{name:"REFRESH",exact:true}).waitFor();
 assert.equal(await viewerEquity.getByRole("button",{name:"CLOSE ALL",exact:true}).count(),0);
 await page.keyboard.press("Escape");
 const tickChart=page.getByRole("region",{name:"Tick stream chart"});
 for(const symbol of ["XAUUSD","BTCUSD","EURUSD"]){
  await tickChart.getByText(symbol,{exact:true}).waitFor();
  await tickChart.locator(`[data-tick-series="${symbol}"]`).waitFor({state:"attached"});
 }
 await page.getByRole("img",{name:"Continuous meteor rain with 100 display points"}).waitFor();
 await page.getByText(/(?:D3|DECISION|[A-Za-z0-9_.:-]+)\s*·\s*DOWNTREND/).first().waitFor();
 assert.equal(await page.getByRole("gridcell").count(),168);
 assert.equal(await page.getByRole("row").count(),12);
 assert.equal((await page.getByRole("grid").innerText()).trim(),"","Matrix contains only cells");
 const cellBox=await page.getByRole("gridcell").first().boundingBox();
 assert.ok(Math.abs(cellBox.width-16)<.1&&Math.abs(cellBox.height-16)<.1,"16px square cells");
 const stageBox=await page.locator(".lc-stage").boundingBox(),panelBox=await page.locator(".lc-wall-panel").boundingBox();
 assert.ok(panelBox.width<=330&&stageBox.width>panelBox.width*2,"Compact right column prioritizes the sky");
 await page.getByText("60 / 100",{exact:true}).waitFor();
 await page.evaluate(()=>{window.firstMatrixCell=document.querySelector(".lc-pulse-cell")});
 await page.waitForTimeout(500);
 assert.ok(await page.evaluate(()=>window.firstMatrixCell===document.querySelector(".lc-pulse-cell")),"Ticks must not remount matrix cells");
 await page.waitForFunction(()=>new Set(Array.from(document.querySelectorAll(".lc-pulse-cell")).map(e=>e.style.backgroundColor)).size>=3);
 const before=await page.locator(".lc-ticker.selected b").innerText();
 await page.waitForFunction(value=>document.querySelector(".lc-ticker.selected b")?.textContent!==value,before,{timeout:3000});
 const selected=await page.locator(".lc-ticker.selected b").innerText();
 assert.ok((await page.locator(".lc-dynamics .lc-panel-title").getAttribute("title")).includes(selected+"m"));
 assert.equal(await page.locator(".lc-supernova-card").count(),0,"No replay of historical completions");
 viewer.emitResearch({id:"1",symbol:"XAUUSDm",label:"3/5 SELL",verdict:"MIXED",confidence:.15,occurred_at:new Date().toISOString()});
 await page.waitForFunction(()=>Number(document.querySelector(".lc-ingress-canvas")?.dataset.flightCount)===1,null,{timeout:5000});
 if(process.env.FOREX_UI_SCREENSHOT_DIR){await page.waitForTimeout(250);await page.screenshot({path:process.env.FOREX_UI_SCREENSHOT_DIR+"/compact-ingress.png"})}
 await page.getByLabel("Supernova event").waitFor({timeout:6000});
 const overlay=await page.getByLabel("Supernova event").boundingBox();
 assert.ok(overlay.width<=165,"Compact supernova telemetry");
 await page.getByText("MIXED · 15%",{exact:true}).waitFor();
 if(process.env.FOREX_UI_SCREENSHOT_DIR)await page.screenshot({path:process.env.FOREX_UI_SCREENSHOT_DIR+"/violet-fixture-desktop.png"});
 await page.waitForTimeout(2200);
 assert.equal(await page.getByLabel("Supernova event").count(),0,"Same response cannot burst again on polls");
 // A tight batch of three replaces the oldest, including its incoming flight.
 viewer.emitResearch({id:"2",kind:"news",symbol:"XAUUSDm",label:"SECOND",verdict:"NEWS",confidence:.5,occurred_at:new Date().toISOString()});
 viewer.emitResearch({id:"3",kind:"signal",symbol:"XAUUSDm",label:"THIRD",verdict:"MIXED",confidence:.2,occurred_at:new Date().toISOString()});
 viewer.emitResearch({id:"4",kind:"news",symbol:"BTCUSDm",label:"FOURTH",verdict:"NEWS",confidence:.5,occurred_at:new Date().toISOString()});
 await page.waitForFunction(()=>Number(document.querySelector(".lc-ingress-canvas")?.dataset.flightCount)===2,null,{timeout:5000});
 await page.locator('.lc-supernova-card[data-event-id="3"]').waitFor({timeout:5000});
 await page.locator('.lc-supernova-card[data-event-id="4"]').waitFor({timeout:5000});
 assert.equal(await page.locator('.lc-supernova-card[data-event-id="2"]').count(),0,"Third arrival instantly evicts the oldest");
 assert.ok(Number(await page.locator(".lc-orbital-canvas").getAttribute("data-active-events"))<=2);
 assert.equal(await page.getByLabel("Supernova event").count(),2);
 await page.waitForTimeout(2200);
 assert.equal(await page.getByLabel("Supernova event").count(),0,"Each information card expires after two seconds");
 const cfg=viewer.currentConfig();viewer.updateConfig({...cfg,orbital:{...cfg.orbital,minStars:120,maxStars:120}});
 await page.getByRole("img",{name:"Continuous meteor rain with 120 display points"}).waitFor({timeout:8000});
 viewer.updateConfig({...cfg,supernova:{...cfg.supernova,pollMs:1}});
 await page.waitForTimeout(2500);
 assert.equal(await page.getByRole("img",{name:"Continuous meteor rain with 120 display points"}).count(),1,"Invalid config retains last known good");
 viewer.updateConfig(cfg);
 await page.getByRole("img",{name:"Continuous meteor rain with 100 display points"}).waitFor({timeout:8000});
 await page.setViewportSize({width:390,height:844});
 assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 assert.ok((await page.locator(".lc-stage").boundingBox()).height>=350);
 if(process.env.FOREX_UI_SCREENSHOT_DIR)await page.screenshot({path:process.env.FOREX_UI_SCREENSHOT_DIR+"/violet-fixture-mobile.png",fullPage:true});
 await page.emulateMedia({reducedMotion:"reduce"});
 await page.getByRole("img",{name:"Continuous meteor rain with 100 display points"}).waitFor();
 await page.getByRole("button",{name:"LOG OUT"}).click();await page.waitForURL("**/lan/login");
 assert.equal((await ctx.request.get(viewerURL+"/api/status")).status(),401);
 assert.equal(viewer.controls(),0);
 const own=await browser.newPage();await own.goto(ownerURL);await own.locator(".lc-root").waitFor();
 const ownControls=await openControls(own);
 const autoBtn=ownControls.getByRole("button",{name:"Scheduled Auto Update",exact:true});
 const updateNowBtn=ownControls.getByRole("button",{name:"Update Now",exact:true});
 await own.waitForFunction(()=>document.querySelector(".lc-auto-update-btn")&&!document.querySelector(".lc-auto-update-btn").disabled);
 assert.equal(await autoBtn.getAttribute("aria-pressed"),"false");
 await autoBtn.click();
 await own.waitForFunction(()=>document.querySelector(".lc-auto-update-btn")?.getAttribute("aria-pressed")==="true");
 await autoBtn.click();
 await own.waitForFunction(()=>document.querySelector(".lc-auto-update-btn")?.getAttribute("aria-pressed")==="false");
 owner.setAutoUpdateFailure(true);
 await updateNowBtn.click();
 await ownControls.getByRole("alert").getByText("Không tìm thấy token trong cấu hình.").waitFor();
 assert.equal(await ownControls.getByText("AUTH_TOKEN_MISSING",{exact:true}).isVisible(),false);
 await ownControls.getByText("Chi tiết lỗi",{exact:true}).click();
 await ownControls.getByText("AUTH_TOKEN_MISSING",{exact:true}).waitFor();
 owner.setAutoUpdateFailure(false);
 await updateNowBtn.click();
 await ownControls.getByText("Không có bản mới hơn (v0.3.14).",{exact:true}).waitFor();
 await ownControls.getByRole("button",{name:"SYSTEM DIAGNOSTICS"}).click();
 await ownControls.getByText("Lịch quá hạn",{exact:true}).waitFor();
 await ownControls.getByText("GRAPH PROVENANCE").waitFor();
 await ownControls.getByRole("button",{name:"CONFIG",exact:true}).click();
 const configuration=own.getByRole("dialog",{name:"System Configuration"});
 assert.equal(await configuration.getByRole("button",{name:"SYSTEM DIAGNOSTICS"}).count(),0);
 await configuration.getByRole("button",{name:"ECONOMIC CALENDAR"}).click();
 await configuration.getByText("Lịch quá hạn",{exact:true}).waitFor();
 await configuration.getByRole("button",{name:"EQUITY & TRADES"}).click();
 const actionCard=configuration.locator(".lc-refresh-card");
 await actionCard.getByRole("button",{name:"REFRESH",exact:true}).waitFor();
 assert.doesNotMatch(await actionCard.innerText(),/mốc lệnh đóng|exit deals/);
 const closeAll=actionCard.getByRole("button",{name:"CLOSE ALL",exact:true});
 await closeAll.click();
 const closeConfirm=own.getByRole("alertdialog",{name:"Xác nhận CLOSE ALL"});
 await closeConfirm.getByText(/Đóng 2 vị thế đang mở/).waitFor();
 assert.equal(await closeConfirm.getByRole("textbox").count(),0);
 await own.keyboard.press("Escape");
 await closeConfirm.waitFor({state:"hidden"});
 assert.deepEqual(owner.closeAllPosts(),[]);
 assert.equal(await closeAll.evaluate(el=>el===document.activeElement),true);
 await closeAll.click();
 await closeConfirm.getByRole("button",{name:"CONFIRM CLOSE ALL",exact:true}).click();
 await closeConfirm.getByText("Vị thế còn mở: 41").waitFor();
 assert.deepEqual(owner.closeAllPosts(),[{confirmation:"CLOSE ALL",snapshot:strategyRevision}]);
 assert.equal(await closeConfirm.getByText("Broker đã xác minh đóng hết vị thế.").count(),0);
 await closeConfirm.getByRole("button",{name:"Đóng",exact:true}).click();
 assert.equal(owner.controls(),0);
 await configuration.getByRole("button",{name:"Close",exact:true}).click();
 await openControls(own);
 await own.waitForFunction(()=>Array.from(document.querySelectorAll("button")).some(b=>b.textContent.trim()==="ARM"&&!b.disabled));
 assert.equal(await own.getByRole("button",{name:"ARM",exact:true}).isDisabled(),false);
 // The rendered dialog consumes this observed response; revision is not displayed as text.
 const observedStrategies=own.waitForResponse(r=>new URL(r.url()).pathname==="/api/strategies"&&r.request().method()==="GET");
 await own.getByRole("button",{name:"ARM",exact:true}).click();
 const observed=await (await observedStrategies).json();
 assert.equal(observed.revision,strategyRevision);
 assert.equal(observed.applied_revision,observed.revision);
 assert.equal(observed.applied,true);assert.equal(observed.compatible,true);
 assert.equal(await own.getByRole("dialog").getByRole("textbox").count(),0);
 assert.equal(owner.controls(),0,"Opening the dialog must not send a control request");
 await own.getByRole("button",{name:"CONFIRM",exact:true}).click();
 const authorization=own.getByRole("dialog",{name:"Trading authorization"});
 await authorization.getByRole("alert").getByText("Không thể hoàn tất thao tác điều khiển.").waitFor();
 await authorization.getByText("Chi tiết lỗi",{exact:true}).click();
 await authorization.getByText("FIXTURE_CONTROL_REJECTED",{exact:true}).waitFor();
 assert.equal(owner.controls(),1);
 assert.deepEqual(owner.controlRequests(),[{path:"/api/control/arm",method:"POST",body:{confirmation:"ARM",revision:observed.revision}}]);
 await own.getByRole("button",{name:"Close",exact:true}).click();
 // Missing strategy evidence must still disable the confirmation button.
 owner.setStrategyEvidence(false);
 await openControls(own);
 await own.getByRole("button",{name:"ARM",exact:true}).click();
 await authorization.getByRole("alert").waitFor();
 await authorization.getByText("Chi tiết lỗi",{exact:true}).click();
 await authorization.getByText("STRATEGY_CONFIG_PENDING_WORKER_ACK",{exact:true}).waitFor();
 assert.equal(await own.getByRole("button",{name:"CONFIRM",exact:true}).isDisabled(),true);
 assert.equal(owner.controls(),1,"Missing evidence must not send a control request");
 await own.getByRole("button",{name:"Close",exact:true}).click();
 owner.setStrategyEvidence(true);
 if(JSON.parse(readFileSync(resolve(dist,"build-integrity.json"),"utf8")).release_id){
  owner.setRelease("v0.1.0:previous");
  await own.getByRole("button",{name:"RELOAD",exact:true}).waitFor();
  await openControls(own);
  assert.equal(await own.getByRole("button",{name:"ARM",exact:true}).isDisabled(),true);
  assert.equal(await own.getByRole("button",{name:"KILL",exact:true}).isDisabled(),false);
  assert.equal(owner.controls(),1);
 }
 const denied=await browser.newPage();await denied.goto(unverifiedURL);await denied.locator(".lc-root").waitFor();
 await openControls(denied);
 assert.equal(await denied.getByRole("button",{name:"ARM",exact:true}).isDisabled(),true);
 assert.deepEqual(errors,[]);
 console.log("PASS: 100-point rain, 12x14 actual tick deltas, violet palette, compact deduplicated D3 bursts, rotation, config reload, mobile/reduced-motion, authenticated Viewer/Owner and rejected control acknowledgement");
}finally{
 if(browser)await browser.close();
 viewer.close();owner.close();unverified.close();
}
