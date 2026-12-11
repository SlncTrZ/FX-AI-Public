// End-to-end sole closed-deal growth chart; real React/Vite/Chromium with a simulated API.
import assert from "node:assert/strict";
import {fileURLToPath} from "node:url";
import {dirname,resolve} from "node:path";
import {createServer} from "vite";
import {chromium} from "playwright-core";

const root=resolve(dirname(fileURLToPath(import.meta.url)),"..");
const minute=(time,trades,delta,cumulative,balance)=>({
  minute_utc:time, minute_epoch:time ? Date.parse(time)/1000 : 0,
  trades_in_minute:trades,cumulative_trades:cumulative,
  minute_net_pnl:delta,cumulative_pnl:balance-1000,balance,
  observed_balance:null,observed_equity:null,
});
const fixture={
  source:"forex_ai_equity_history",
  trade_history:{state:"AVAILABLE"},
  minute_history_state:"AVAILABLE",
  bind_baseline:1000,
  minute_trade_points:[
    minute(null,0,0,0,1000),
    minute("2026-11-22T11:19:00+00:00",1,4,1,1004),
    minute("2026-11-22T11:28:00+00:00",2,-1,3,1003),
  ],
  // Backend may still provide 4h fields. The UI must not render them.
  sampled_points:[{bucket_start_utc:"2026-11-22T08:00:00Z",captured_at_utc:"2026-11-22T08:02:00Z",equity:1500,balance:1000,status:"OBSERVED",currency:"USD"}],
  points:[{id:1,time:"2026-11-22T11:30:00Z",equity:1200,balance:1003}],
  trades:[{ticket:21,position_id:23,symbol:"BTCUSDm",side:"BUY",volume:0.01,
    price_open:100,price_close:104,open_time_ms:1795346000000,
    close_time_ms:1795346344733,profit:3,net_profit:3,comment:"fixture"}],
};
const server=await createServer({root,configFile:false,logLevel:"error",
  cacheDir:"node_modules/.vite-equity-closed-trades-acceptance",
  server:{host:"127.0.0.1",port:0},
  plugins:[{name:"closed-deals-fixture",configureServer(s){
    s.middlewares.use(async(req,res,next)=>{
      if(req.url?.startsWith("/api/equity-history")){
        res.setHeader("Content-Type","application/json");
        res.end(JSON.stringify(fixture));return;
      }
      if(req.url!=="/closed-deals-fixture")return next();
      try{
        res.setHeader("Content-Type","text/html");
        res.end(await s.transformIndexHtml(req.url,`<!doctype html><html><body>
<div id="root"></div><script type="module">
import React from "react";
import {createRoot} from "react-dom/client";
import {EquityCurveAndTrades} from "/src/EquityCurveAndTrades.tsx";
import "/src/live-cockpit.css";
const root=createRoot(document.getElementById("root"));
window.updateFinancial=(balance,equity)=>root.render(React.createElement(EquityCurveAndTrades,{
  currency:"USD",baseV0:1000,currentBalance:balance,currentEquity:equity
}));
window.updateFinancial(1003,1012);
</script></body></html>`));
      }catch(error){next(error)}
    });
  }}],
});
let browser;
try{
  await server.listen();
  browser=await chromium.launch({executablePath:process.env.CHROMIUM_BIN||"/usr/bin/chromium",
    headless:true,args:["--no-sandbox"]});
  const page=await browser.newPage({viewport:{width:1280,height:900}});
  await page.goto(server.resolvedUrls.local[0]+"closed-deals-fixture");
  await page.locator(".lc-equity-svg path[stroke='#00f2fe']").waitFor({timeout:18000});
  const chartTitle=await page.locator(".lc-equity-chart-header").innerText();
  assert.match(chartTitle,/TĂNG TRƯỞNG LỆNH ĐÓNG/);
  assert.doesNotMatch(chartTitle,/4H|RAW/);
  assert.equal(await page.locator(".lc-equity-svg rect[data-sample-utc]").count(),0);
  const path=await page.locator(".lc-equity-svg path[stroke='#00f2fe']").getAttribute("d");
  assert.equal((path.match(/L/g)||[]).length,2);
  assert.match(await page.locator(".lc-equity-svg").textContent(),/X = 3 lệnh/);
  assert.equal(await page.locator(".lc-trades-badge").innerText(),"1 DEALS");
  const pathBefore=path;
  await page.evaluate(()=>window.updateFinancial(9000,9100));
  await page.waitForTimeout(80);
  assert.equal(await page.locator(".lc-equity-svg path[stroke='#00f2fe']").getAttribute("d"),pathBefore,
    "live equity must not forge closed trade growth");
  assert.match(await page.locator(".lc-equity-stat-card").first().innerText(),/9,100/);
  console.log("EQUITY_CLOSED_DEALS_CHROMIUM_ACCEPTANCE_PASS");
}finally{
  await browser?.close();
  await server.close();
}
