import {useEffect,useState} from "react";
import {formatOperatorLog} from "./log-reasons";

type LogEvent={
 time:string;level:string;component:string;event:string;symbol?:string|null;details?:unknown;
};
type LogResponse={events:LogEvent[];source:"audit"|"system"};

const time=(iso:string)=>{
 const parsed=Date.parse(iso);
 return Number.isFinite(parsed)?new Date(parsed).toLocaleTimeString("vi-VN",{timeZone:"Asia/Ho_Chi_Minh",hour12:false}):iso;
};

const NOISY_EVENTS=new Set([
 "MARKET_INTELLIGENCE_OBSERVATION",
 "SIGNAL_MATRIX_OBSERVATION",
 "SHADOW_SIGNAL_SCORE",
 "ORBITAL_DISPLAY_EVENT",
 "V1_SYMBOL_SCAN_LATENCY",
 "V1_SCAN_LATENCY",
 "STRATEGY_CONDITION_REVIEW",
 "EXECUTION_TERMINAL_READINESS",
 "D3_CONTINUOUS_HEARTBEAT",
]);

/** Read-only operational log view for System Diagnostics. */
export function SystemLogs(){
 const [source,setSource]=useState<"audit"|"system">("audit");
 const [events,setEvents]=useState<LogEvent[]>([]);
 const [filter,setFilter]=useState("");
 const [showAll,setShowAll]=useState(false);
 const [error,setError]=useState("");
 const [busy,setBusy]=useState(false);
 useEffect(()=>{
  let disposed=false,busyLocal=false;
  const load=async()=>{
   if(busyLocal)return;busyLocal=true;
   try{
    const response=await fetch(`/api/events?source=${source}&limit=120`,{
     cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
    if(!response.ok)throw Error("LOGS UNAVAILABLE");
    const data:LogResponse=await response.json();
    if(!disposed&&Array.isArray(data.events)){
     setEvents(data.events);setError("");
    }
   }catch{if(!disposed)setError("LOGS UNAVAILABLE")}
   finally{busyLocal=false}
  };
  void load();const timer=setInterval(()=>void load(),5000);
  return()=>{disposed=true;clearInterval(timer)};
 },[source]);
 const needle=filter.trim().toLowerCase();
 const visible=events.filter(item=>{
  if(!showAll&&NOISY_EVENTS.has(item.event))return false;
  if(!needle)return true;
  return [item.event,item.component,item.level,item.symbol,JSON.stringify(item.details??"")]
   .some(value=>String(value??"").toLowerCase().includes(needle));
 });
 const refresh=async()=>{
  if(busy)return;setBusy(true);
  try{
   const response=await fetch(`/api/events?source=${source}&limit=120`,{
    cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
   if(!response.ok)throw Error();
   const data:LogResponse=await response.json();
   if(Array.isArray(data.events)){setEvents(data.events);setError("")}
  }catch{setError("LOGS UNAVAILABLE")}
  finally{setBusy(false)}
 };
 return <div className="lc-logs" role="region" aria-label="System logs">
  <div className="lc-logs-toolbar">
   <div className="lc-logs-sources" role="group" aria-label="Log source">
    <button type="button" aria-pressed={source==="audit"} onClick={()=>setSource("audit")}>AUDIT</button>
    <button type="button" aria-pressed={source==="system"} onClick={()=>setSource("system")}>SYSTEM</button>
   </div>
   <input value={filter} onChange={event=>setFilter(event.target.value)}
    placeholder="Filter event, component, symbol or detail…" aria-label="Filter logs" spellCheck={false}/>
   <button type="button" aria-pressed={!showAll} onClick={()=>setShowAll(value=>!value)}>
    {showAll?"FOCUS":"ALL"}
   </button>
   <button type="button" disabled={busy} onClick={()=>void refresh()}>{busy?"LOADING…":"REFRESH"}</button>
   <span className="lc-logs-count">LOGS (UTC+7) · {visible.length} / {events.length}</span>
  </div>
  {error&&<p role="alert" className="lc-control-error">{error}</p>}
  <div className="lc-logs-list" role="log" aria-live="polite">
   {visible.map((item,index)=>{
    const formatted=formatOperatorLog(item);
    return <article className="lc-logs-row" key={`${item.time}-${item.event}-${index}`}>
     <details className="lc-logs-details">
      <summary className="lc-logs-summary-row">
       <span className="lc-logs-main">
        {item.symbol&&<span className="lc-logs-symbol">{item.symbol}</span>}
        <span className="lc-logs-summary">{formatted.summary || item.event}</span>
       </span>
       <span className="lc-logs-meta">
        <span className={`lc-logs-level is-${String(item.level).toLowerCase()}`}>{item.level}</span>
        <time dateTime={item.time}>{time(item.time)}</time>
       </span>
      </summary>
      <pre>{JSON.stringify({event:item.event,component:item.component,time:item.time,reasons:formatted.rawReasons,details:formatted.safeDetails},null,2)}</pre>
     </details>
    </article>;
   })}
   {!visible.length&&!error&&<p className="lc-empty-history">{events.length?"NO MATCHING LOGS":"NO LOGS YET"}</p>}
  </div>
 </div>;
}
