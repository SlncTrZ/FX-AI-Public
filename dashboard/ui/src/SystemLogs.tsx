import {useEffect,useState} from "react";
import {formatOperatorLog} from "./log-reasons";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";

type LogEvent={
 time:string;level:string;component:string;event:string;symbol?:string|null;details?:unknown;
};
type LogResponse={events:LogEvent[];source:"audit"|"system"};

async function readLogs(source:LogResponse["source"]):Promise<LogResponse>{
 const response=await fetch(`/api/events?source=${source}&limit=120`,{
  cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
 if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
 const data:LogResponse=await response.json();
 if(!Array.isArray(data?.events))throw Error("INVALID_LOG_RESPONSE");
 return data;
}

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
 const [error,setError]=useState<{cause:unknown}|null>(null);
 const [busy,setBusy]=useState(false);
 useEffect(()=>{
  let disposed=false,busyLocal=false;
  const load=async()=>{
   if(busyLocal)return;busyLocal=true;
   try{
    const data=await readLogs(source);
    if(!disposed){
     setEvents(data.events);setError(null);
    }
   }catch(cause){if(!disposed)setError({cause})}
   finally{busyLocal=false}
  };
  void load();const timer=setInterval(()=>void load(),5000);
  return()=>{disposed=true;clearInterval(timer)};
 },[source]);
 const needle=filter.trim().toLowerCase();
 const visible=events.filter(item=>showAll||!NOISY_EVENTS.has(item.event)).map(item=>({item,formatted:formatOperatorLog(item)}))
  .filter(({item,formatted})=>!needle||[item.event,item.component,item.level,item.symbol,formatted.summary,JSON.stringify(formatted.safeDetails)]
    .some(value=>String(value??"").toLowerCase().includes(needle)));
 const refresh=async()=>{
  if(busy)return;setBusy(true);
  try{
   const data=await readLogs(source);
   setEvents(data.events);setError(null);
  }catch(cause){setError({cause})}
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
  {error&&<OwnerErrorNotice error={error.cause} fallback="Không tải được nhật ký hệ thống."/>}
  <div className="lc-logs-list" role="log" aria-live="polite">
   {visible.map(({item,formatted},index)=>{
    return <article className="lc-logs-row" key={`${item.time}-${item.event}-${index}`}>
     <details className="lc-logs-details">
      <summary className="lc-logs-summary-row">
       <span className="lc-logs-main">
        {item.symbol&&<span className="lc-logs-symbol">{item.symbol}</span>}
        <span className="lc-logs-summary">{formatted.summary}</span>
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
   {!visible.length&&!error&&<p className="lc-empty-history">{events.length?"Không tìm thấy nhật ký phù hợp.":"Chưa có nhật ký."}</p>}
  </div>
 </div>;
}
