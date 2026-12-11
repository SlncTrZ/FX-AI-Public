// UI research projection of the diagnostic condition observer.
// Rows come from the configured package instances (instrument + decision
// timeframe); the five indicator checks are one documented diagnostic proxy.
// Not a scanner-entry parity claim: do not promote observation to order authority.
import type {WallCell,WallSymbol} from "./types";
import {canonicalSymbol} from "./symbol-contract.mjs";

export const PROXY_POLICY="strategy-conditions-observe-v1";
export const PROXY_THRESHOLD=0.4;
export const PROXY_INDICATORS=["ST","EMA","RSI","ADX","VOL"] as const;

export type ProxyStrategy={strategyId:string;instrument:string;timeframe:string};

export type ProxyStatus="PASS"|"FAIL"|"UNKNOWN";
export type ProxyCheck={id:string;status:ProxyStatus;cell:WallCell|null};
export type ProxyRow={
 strategyId:string;timeframe:string;side:"BUY"|"SELL";
 checks:ProxyCheck[];passed:number;available:number;observedThreshold:boolean;
};

/** Catalog rows: one per configured instance, nothing inferred from an id. */
export function proxyStrategiesFromInstances(
 instances: ReadonlyArray<{strategy_type?:string;id?:string;symbols?:readonly string[];decision_timeframe?:string|null;parameters?:Record<string,unknown>}>,
): ProxyStrategy[]{
 const rows:ProxyStrategy[]=[];
 for(const item of instances){
  const strategyId=item.strategy_type||item.id||"";
  const symbol=(item.symbols??[]).find((s)=>typeof s==="string"&&s.trim())??"";
  const rawTf=item.decision_timeframe??item.parameters?.decision_timeframe;
  const timeframe=typeof rawTf==="string"?rawTf.trim().toUpperCase():"";
  if(!strategyId||!symbol||!timeframe)continue;
  rows.push({strategyId,instrument:canonicalSymbol(symbol.trim()),timeframe});
 }
 return rows;
}

export function researchProxyRows(
 symbol:string,
 market:WallSymbol|undefined,
 side:"BUY"|"SELL",
 strategies:readonly ProxyStrategy[],
):ProxyRow[]{
 const validMarket=market?.market_state==="ACTIVE"&&Number.isFinite(market.age_seconds)&&market.age_seconds<=960;
 const direction=side==="BUY"?"BULL":"BEAR";
 const target=canonicalSymbol(symbol);
 return strategies
  .filter((row)=>canonicalSymbol(row.instrument)===target)
  .map(({strategyId,timeframe})=>{
   // A timeframe without a public Signal Wall frame stays UNKNOWN, never inferred.
   const cells=validMarket?market.timeframes.find(frame=>frame.timeframe===timeframe)?.cells:undefined;
   const checks=PROXY_INDICATORS.map(id=>{
    const cell=cells?.find(x=>x.indicator===id)??null;
    const valid=cell?.closed_utc&&["BULL","BEAR","NEUTRAL"].includes(cell.state);
    const status:ProxyStatus=!valid?"UNKNOWN":cell.state===direction?"PASS":"FAIL";
    return {id,status,cell:valid?cell:null};
   });
   const passed=checks.filter(c=>c.status==="PASS").length;
   const available=checks.filter(c=>c.status!=="UNKNOWN").length;
   return {strategyId,timeframe,side,checks,passed,available,
    // Only an OBS threshold preview, not a D3 invocation or scanner admission.
    observedThreshold:available>=4&&passed/PROXY_INDICATORS.length>=PROXY_THRESHOLD};
  });
}
