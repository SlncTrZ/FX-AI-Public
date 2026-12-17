import {canArmControl,canEmergencyControl,resolveSymbolProvenance} from "./instance-truth";
import {tickDynamics} from "./market-dynamics";
import {tickContinuous,snapshotReceipt,twoLayerTickLive,tickLiveWithHistory} from "./tick-continuity";
import {capabilityScope,capabilityVersion} from "./control-scope";
import {ObservationHealth} from "./ObservationHealth";
import {lazy,Suspense,useCallback,useEffect,useMemo,useRef,useState} from "react";
import {Activity,AlertTriangle,BarChart3,GitBranch,LineChart,LockKeyhole,RefreshCw,Settings,ShieldCheck,ShieldOff,X} from "lucide-react";
import brandLogo from "./assets/fx-ai-logo.png";
import type {Quote,TickHistoryStatus,TickSnapshot,StatusPayload,RegimeDecision,RegimeResponse,ConfluenceDecision,OrbitalNode,OrbitalResponse} from "./types";
const OrbitalGraph=lazy(()=>import("./OrbitalGraph").then(m=>({default:m.OrbitalGraph})));
import {StrategyControls} from "./StrategyControls";
import {SetupConsole} from "./SetupConsole";
import {EquityCurveAndTrades} from "./EquityCurveAndTrades";
import {CloseAllDialog} from "./CloseAllDialog";
import {ExecutionWorkflow} from "./ExecutionWorkflow";
import {SystemLogs} from "./SystemLogs";
import {EconomicCalendar} from "./EconomicCalendar";
import {beginResetOperation,completeResetOperation} from "./reset-operation";
import {resolveEntryControlState} from "./control-state";
import {describeLastReceipt,describeUpdateOperation,expireUpdateOperation,resolveUpdateOperation,startUpdateOperation} from "./update-operation";
import type {UpdateOperation} from "./update-operation";
import {useDialogFocus} from "./dialog-focus";
import {assertCurrentRelease, releaseHeaders, useReleaseCheck} from "./release";
import {ownerErrorCode,ownerMessage} from "./owner-messages";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {SupernovaHistory} from "./SupernovaHistory";
import {SignalMatrix} from "./SignalMatrix";
import {useUIConfig} from "./ui-config";
import {NewsTerminal} from "./NewsTerminal";
import type {NewsAsset,NewsMeteorMeta} from "./NewsTerminal";

type OpenPosition={symbol:string;side:"BUY"|"SELL"|null;tick_size:number|null;tick_value_profit:number|null;tick_value_loss:number|null;volume:number;price_open:number;swap:number|null};
type LiveStatus=StatusPayload & {
 account:StatusPayload["account"] & {identity?:{login:number;server:string;currency:string}|null;financials:(NonNullable<StatusPayload["account"]["financials"]> & {open_positions?:OpenPosition[]})|null;financial_state?:string;financial_source?:string;financial_reason?:string};
 metrics:StatusPayload["metrics"] & {floating_pnl?:number|null;realized_pnl_utc_day?:number|null};
 health:StatusPayload["health"] & {heartbeat_state?:string;reasons:string[]};
};
type Watch={quote:(Quote & {broker_symbol?:string})|null;history:Quote[]};
type Control="arm"|"disarm"|"kill"|"unkill";
const watchSymbols=["XAUUSD","BTCUSD","EURUSD"];
const weekendWatchSymbols=["BTCUSD"];
const weekendGoldSymbols=["XAUUSD","BTCUSD"];
type ObservationFeed<T>={state:"loading"|"error"}|{state:"ready";rows:T[]};
type Alignment={symbol:string;score:number|null;side:string|null};
type ReasonDetail={code:string;message:string};
const describeStatusReason=(code:string|undefined,details:ReasonDetail[]|undefined,fallback:string)=>
 ownerMessage({code,humanMessage:details?.find(detail=>detail.code===code)?.message},fallback);
import {canonicalSymbol} from "./symbol-contract.mjs";
const watchSlotForSymbol=(sym:string):string=>{
 const canon=canonicalSymbol(sym);
 if(watchSymbols.includes(canon))return canon;
 const upper=String(sym||"").toUpperCase();
 for(const base of watchSymbols){if(upper.startsWith(base)&&!(base.endsWith("USD")&&upper.slice(base.length).startsWith("T")))return base;}
 return canon;
};
const watchDisplayLabel=(slot:string,brokerSymbol?:string|null):string=>{
 if(brokerSymbol&&canonicalSymbol(brokerSymbol)!==slot)return brokerSymbol;
 return canonicalSymbol(slot);
};
const symbolDp=(sym:string)=>watchSlotForSymbol(sym)==="EURUSD"?5:2;
const cash=(v:number|null|undefined,currency?:string|null)=>typeof v!=="number"||!Number.isFinite(v)||!currency?"—":v.toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2})+" "+currency;
const nfmt=(v:number|null|undefined,dp=2)=>v==null?"—":Number(v).toLocaleString("en-US",{minimumFractionDigits:dp,maximumFractionDigits:dp});
const limit=(v:number)=>Math.max(0,Math.min(1,v));
const norm=(v:number)=>Math.max(-1,Math.min(1,v));
const nowDate=()=>new Date().toLocaleTimeString("en-GB",{hour12:false});
const utcStamp=(v:string|null|undefined)=>{
 if(!v||!Number.isFinite(Date.parse(v)))return "UNKNOWN UTC";
 return new Date(v).toISOString().slice(0,19).replace("T"," ")+"Z";
};
const observationAge=(clock:number,v:string|null|undefined)=>{
 if(!v||!Number.isFinite(Date.parse(v)))return "AGE UNKNOWN";
 const sec=Math.floor((clock-Date.parse(v))/1000);
 return sec<0?"CLOCK SKEW":sec<60?sec+"s AGO":sec<3600?Math.floor(sec/60)+"m AGO":Math.floor(sec/3600)+"h AGO";
};
const loopbackOwner=()=>window.location.protocol==="http:"&&["127.0.0.1","localhost","[::1]"].includes(window.location.hostname);
import {fetchData,isHttpError,operatorRequestError,refreshQueue} from "./http";

function PriceChart({history,symbol}:{history:Quote[];symbol:string}){
 const points=useMemo(()=>{
  const vals=history.map(q=>(q.bid+q.ask)/2);
  if(vals.length<2)return "";
  const low=Math.min(...vals),high=Math.max(...vals),span=high-low||.01;
  return vals.map((v,i)=>`${7+i/(vals.length-1)*486},${137-125*(v-low)/span}`).join(" ");
 },[history]);
 return <div className="lc-chart" role="img" aria-label={`Recent verified ${symbol} broker ticks`}>
   <svg viewBox="0 0 500 145" preserveAspectRatio="none">
    <path d="M0 35 H500 M0 75 H500 M0 115 H500" stroke="#203e38" strokeWidth=".5" fill="none"/>
    {points&&<polyline points={points} fill="none" stroke={symbol.startsWith("BTC")?"#72edc7":"#c1bb88"} strokeWidth="2.2" strokeLinejoin="round" strokeLinecap="round"/>}
   </svg>
   {!points&&<span className="lc-empty-chart">NO RECENT VERIFIED TICKS</span>}
 </div>
}
function SignalDot({active,onMs,offMs,reduced}:{active:boolean;onMs:number;offMs:number;reduced:string}){
 const [lit,setLit]=useState(true);
 useEffect(()=>{
  const query=matchMedia("(prefers-reduced-motion: reduce)");
  let timer:ReturnType<typeof setTimeout>|undefined,disposed=false;
  const run=()=>{
   if(timer)clearTimeout(timer);setLit(true);
   if(!active||reduced==="always"||reduced==="system"&&query.matches)return;
   let on=true;
   const tick=()=>{if(disposed)return;on=!on;setLit(on);timer=setTimeout(tick,on?onMs:offMs)};
   timer=setTimeout(tick,onMs);
  };
  run();query.addEventListener("change",run);
  return()=>{disposed=true;if(timer)clearTimeout(timer);query.removeEventListener("change",run)};
 },[active,onMs,offMs,reduced]);
 return <i className={"lc-signal-dot"+(active?" is-active":"")} style={{opacity:active?(lit?1:0):.25}}
  aria-label={active?"Observed signal active":"No active observed signal"}/>;
}
function Gauge({name,value,min=0,max=1,subtitle,active=false,config}:{name:string;value:number|null;min?:number;max?:number;subtitle?:string;active?:boolean;config:ReturnType<typeof useUIConfig>["config"]}){
 const frac=value==null?0:limit((value-min)/(max-min));
 const formatted=value==null?"—":(name==="D3 LEVEL"||name==="AI LEVEL")?String(Math.round(value))+"/5":value.toFixed(2);
 return <div className="lc-gauge">
   <div className="lc-gauge-top"><strong><SignalDot active={active} onMs={config.dynamics.blinkOnMs} offMs={config.dynamics.blinkOffMs} reduced={config.effects.reducedMotion}/>{name}</strong><b>{formatted}</b></div>
   <div className={min<0?"lc-track bipolar":"lc-track"}><div className="lc-track-mid"/>
     <i style={{...(min<0?{left:`${Math.min(frac,.5)*100}%`,width:`${Math.abs(frac-.5)*100}%`}:{left:0,width:`${frac*100}%`}),opacity:value==null?0:1}}/>
   </div>
   {subtitle&&<small>{subtitle}</small>}
 </div>;
}
function Card({label,value,negative,positive,rightLabel,rightValue,onClick,clickable,title}:{label:string;value:string;negative?:boolean;positive?:boolean;rightLabel?:string;rightValue?:string;onClick?:()=>void;clickable?:boolean;title?:string}){
 return <div
  className={"lc-fin-card lc-fin-minimal" + (clickable ? " is-clickable" : "")}
  onClick={onClick}
  title={title}
  role={clickable ? "button" : undefined}
  tabIndex={clickable ? 0 : undefined}
  onKeyDown={clickable ? (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onClick?.(); } } : undefined}
 >
  <div style={{display:"flex",justifyContent:"space-between",alignItems:"baseline",width:"100%"}}>
   <small style={clickable ? {display:"inline-flex",alignItems:"center",gap:"4px",color:"#dff9fb"} : undefined}>{label} {clickable && <LineChart size={11} style={{color:"#00f2fe"}}/>}</small>
   {rightLabel&&<small style={{color:"#a855f7",fontWeight:700,letterSpacing:"0.5px"}}>{rightLabel}</small>}
  </div>
  <div style={{display:"flex",justifyContent:"space-between",alignItems:"baseline",width:"100%"}}>
   <strong className={negative?"lc-pnl-negative":positive?"lc-pnl-positive":""}>{value}</strong>
   {rightValue&&<span style={{color:"#db9dff",fontSize:"11px",fontWeight:600,fontVariantNumeric:"tabular-nums"}}>{rightValue}</span>}
  </div>
 </div>;
}
function AccountSummary({status,floatingPnl,onClick}:{status:LiveStatus|null;floatingPnl?:number|null;onClick:()=>void}){
 const live=status?.account.financial_state==="LIVE"&&status.account.financials!=null;
 const financials=live?status.account.financials:null;
 const metrics=live?status.metrics:null;
 const currency=financials?.currency||(status?.account as any)?.identity?.currency||"UNIT UNKNOWN";
 const money=(value:unknown)=>typeof value==="number"&&Number.isFinite(value)?nfmt(value)+" "+currency:"—";
 const base=live?(financials as any)?.base_v0??(metrics as any)?.base_v0:null;
 const level=live?(financials as any)?.level??(metrics as any)?.level:null;
 const activeFloating=typeof floatingPnl==="number"&&Number.isFinite(floatingPnl)?floatingPnl:metrics?.floating_pnl;
 const isEst=typeof floatingPnl==="number"&&Number.isFinite(floatingPnl);
 const pnl=[["REALIZED · UTC DAY",metrics?.realized_pnl_utc_day],["REALIZED · SESSION",(metrics as any)?.realized_pnl_session],[isEst?"FLOATING PnL (EST)":"FLOATING PnL",activeFloating]] as const;
 return <div className="lc-fin-card lc-account-summary is-clickable" role="button" tabIndex={0} onClick={onClick} onKeyDown={e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();onClick();}}} title="Open Equity & Trades">
  <div className="lc-account-heading"><div><small>BALANCE · MT5 <LineChart size={12}/></small><strong>{money(financials?.balance)}</strong></div><div className="lc-account-base"><small>BASE {money(base)}</small><span>Lv {level??"—"}</span></div></div>
  <div className="lc-account-pnl">{pnl.map(([label,value])=><div key={label}><small>{label}</small><strong className={typeof value==="number"&&Number.isFinite(value)?value<0?"lc-pnl-negative":value>0?"lc-pnl-positive":"":""}>{money(value)}</strong></div>)}</div>
 </div>;
}
const tickColors:Record<string,string>={XAUUSD:"#ffd700",BTCUSD:"#00f2fe",EURUSD:"#8de4a9"};
function TickStreamChart({watch,liveBySymbol}:{watch:Record<string,Watch>;liveBySymbol:Record<string,boolean>}){
 const w=260,h=42,padY=4;
 const buildPath=(quotes:Quote[])=>{
  if(!quotes.length)return{line:'',area:'',last:null as{x:number;y:number;price:number}|null};
  const ticks=quotes.slice(-36);
  const prices=ticks.map(t=>t.bid);
  const min=Math.min(...prices);
  const max=Math.max(...prices);
  const span=max-min;
  const availH=h-padY*2;
  const pts=ticks.map((t,i)=>{
   const x=ticks.length>1?(i/(ticks.length-1))*w:w/2;
   const y=span>0.000001?h-padY-((t.bid-min)/span)*availH:h/2;
   return{x,y,price:t.bid};
  });
  let line=`M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  for(let i=1;i<pts.length;i++){line+=` L${pts[i].x.toFixed(1)},${pts[i].y.toFixed(1)}`;}
  const area=`${line} L${pts[pts.length-1].x.toFixed(1)},${h} L${pts[0].x.toFixed(1)},${h} Z`;
  return{line,area,last:pts[pts.length-1]};
 };
 const series=watchSymbols.map(symbol=>{
  const quote=watch[symbol]?.quote;
  return {symbol,quote,color:tickColors[symbol],path:buildPath(watch[symbol]?.history??[]),
   live:liveBySymbol[symbol]};
 });
 return <div className="lc-fin-card lc-account-freshness lc-tick-chart-card" role="region" aria-label="Tick stream chart">
  <div className="lc-tick-head">
   <small className="lc-tick-title">TICK STREAM</small>
   <div className="lc-tick-pills">
    {series.map(({symbol,quote,color,live})=>{const label=watchDisplayLabel(symbol,quote?.broker_symbol);return <span key={symbol} className="lc-tick-pill" title={quote?`${label} Bid: ${nfmt(quote.bid,symbolDp(symbol))}`:label}>
     <i className={"lc-dot"+(live?" is-live":"")} style={{backgroundColor:color}}/>
     <b>{label}</b>
    </span>;})}
   </div>
  </div>
  <div className="lc-tick-svg-wrap">
   <svg viewBox={`0 0 ${w} ${h}`} preserveAspectRatio="none" className="lc-tick-svg" aria-hidden="true">
    <defs>{series.map(({symbol,color})=><linearGradient key={symbol} id={`lc-tick-fill-${symbol}`} x1="0" y1="0" x2="0" y2="1">
     <stop offset="0%" stopColor={color} stopOpacity="0.24"/><stop offset="100%" stopColor={color} stopOpacity="0"/>
    </linearGradient>)}</defs>
    {[0.25,0.5,0.75].map(fraction=><line key={fraction} x1="0" y1={h*fraction} x2={w} y2={h*fraction} stroke="rgba(206,122,255,0.1)" strokeDasharray="2,3"/>)}
    {series.map(({symbol,color,path})=>path.line&&<g key={symbol} data-tick-series={symbol}>
     <path d={path.area} fill={`url(#lc-tick-fill-${symbol})`}/>
     <path d={path.line} fill="none" stroke={color} strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"/>
     {path.last&&<circle className="lc-tick-last-dot" cx={path.last.x} cy={path.last.y} r="1.6" fill="#ffffff" stroke={color}/>}
    </g>)}
    {!series.some(({path})=>path.line)&&<text x={w/2} y={h/2+3} textAnchor="middle" fill="#8d74a8" fontSize="8" letterSpacing="0.5">WAITING FOR BROKER TICKS…</text>}
   </svg>
  </div>
 </div>;
}
export function ControlDialog({action,onClose,onComplete}:{action:Control|null;onClose:()=>void;onComplete:()=>void}){
   const [expect,setExpect]=useState(""),[error,setError]=useState<Error|string|{code:string;humanMessage?:string}>(""),[ready,setReady]=useState(false),[busy,setBusy]=useState(false);
 const [revision,setRevision]=useState<string|null>(null);
 useEffect(()=>{let disposed=false;setExpect("");setError("");setReady(false);setRevision(null);
  if(!action)return;
   if(action==="arm"){void assertCurrentRelease().then(()=>Promise.all([fetchData<{account_type:string;ready:boolean;reasons:string[];reason_details?:ReasonDetail[]}>("/api/preflight"),fetchData<{revision:string;applied:boolean;compatible:boolean}>("/api/strategies")])).then(([v,s])=>{
   if(disposed)return;
   if(typeof s.revision!=="string"||!s.revision||!s.applied||!s.compatible)throw Error("STRATEGY_CONFIG_PENDING_WORKER_ACK");
   setRevision(s.revision);setExpect("ARM");setReady(v.ready);
   if(!v.ready){const code=v.reasons[0]||"PRECHECK_BLOCKED";setError({code,humanMessage:v.reason_details?.find(detail=>detail.code===code)?.message});}
  }).catch(e=>{if(!disposed)setError(e instanceof Error?e:"BROKER_PREFLIGHT_UNAVAILABLE")});}
  else{setExpect(action==="kill"?"EMERGENCY STOP":action==="unkill"?"CLEAR KILL":"DISARM");setReady(true)}
  return()=>{disposed=true};
 },[action]);
 const dialogRef=useDialogFocus<HTMLElement>({open:Boolean(action),onClose,busy});
 if(!action)return null;
 const submit=async()=>{if(!ready||busy||!expect)return;setBusy(true);
  try{const response=await fetch("/api/control/"+action,{method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},body:JSON.stringify({confirmation:expect,...(action==="arm"?{revision:revision}:{})})});
   const res=await response.json();if(!response.ok||res?.ok!==true||!res?.result)throw operatorRequestError(res,response.status,"CONTROL_NOT_ACKNOWLEDGED");onComplete();onClose();
  }catch(e){setError(e instanceof Error?e:"CONTROL_NOT_ACKNOWLEDGED")}finally{setBusy(false)}};
 return <div className="lc-overlay" role="presentation"><section ref={dialogRef} tabIndex={-1} className="lc-dialog" role="dialog" aria-modal="true" aria-label="Trading authorization">
  <div className="lc-panel-title">OWNER AUTHORIZATION <button onClick={onClose} aria-label="Close"><X size={16}/></button></div>
  <h2>{action.toUpperCase()}</h2><p>{action==="unkill"?"Gỡ KILL và giữ DISARM.":action==="arm"?"Bật quyền mở lệnh khi các kiểm tra broker và chiến lược đã đạt.":"Chặn mở lệnh mới; giữ bảo vệ cho các vị thế đang mở."}</p>
  {error&&<OwnerErrorNotice error={error} fallback="Không thể hoàn tất thao tác điều khiển."/>}
  <button disabled={!ready||!expect||busy} onClick={()=>void submit()}>{busy?"VERIFYING…":"CONFIRM"}</button>
 </section></div>;
}

function ResetConfirmDialog({onCancel,onConfirm,busy}:{onCancel:()=>void;onConfirm:()=>void;busy:boolean}){
 const dialogRef=useDialogFocus<HTMLElement>({open:true,onClose:onCancel,busy});
 return <div className="lc-overlay" role="presentation"><section ref={dialogRef} tabIndex={-1} className="lc-dialog" role="alertdialog" aria-modal="true" aria-label="Xác nhận đặt lại mốc vốn">
  <p>Đặt lại phiên và mốc vốn cho tài khoản đang hiển thị?</p>
  <button type="button" onClick={onCancel}>Hủy</button>
  <button type="button" className="danger" onClick={onConfirm}>CONFIRM RESET BASE</button>
 </section></div>;
}

function ConfigDialog({onClose, onResetComplete, status, readiness, owner, config, initialTab = "strategies"}: {onClose:()=>void; onResetComplete:()=>void; status:any; readiness:any; owner:boolean; config:ReturnType<typeof useUIConfig>["config"]; initialTab?: "strategies"|"equity"|"reset"|"calendar"|"setup"}){
  const [tab, setTab] = useState<"strategies"|"equity"|"reset"|"calendar"|"setup">(initialTab);
  const [closeAllOpen, setCloseAllOpen] = useState(false);
  const [equityRefresh, setEquityRefresh] = useState(0);
 const [confirmResetFor, setConfirmResetFor] = useState<string|null>(null);
 const [busy, setBusy] = useState(false);
 const [error, setError] = useState<Error|string>("");
 const [success, setSuccess] = useState("");
 const dialogRef=useDialogFocus<HTMLElement>({open:true,onClose,busy});
 const identityKey=JSON.stringify(status?.account?.identity??null);
 useEffect(()=>{setConfirmResetFor(null);setSuccess("")},[identityKey]);
 useEffect(()=>{if(tab!=="reset")setConfirmResetFor(null)},[tab]);

 const submitReset = async () => {
  if (tab !== "reset" || confirmResetFor !== identityKey || busy) return;
  setConfirmResetFor(null);
  setBusy(true);
  setError("");
  try {
   const account=status?.account?.identity;
   if(!account)throw Error("RESET_ACCOUNT_IDENTITY_UNAVAILABLE");
   const resetRequestId=beginResetOperation(localStorage,account,()=>crypto.randomUUID());
   const response = await fetch("/api/control/reset_session", {
    method: "POST",
    headers: {"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body: JSON.stringify({confirmation: "RESET SESSION", request_id: resetRequestId, expected_account: account})
   });
   const res = await response.json();
   if (!response.ok || res?.ok !== true || !res?.result?.session_id) throw operatorRequestError(res,response.status,"RESET_FAILED");
   completeResetOperation(localStorage,account,resetRequestId,res.result.account_identity);
   setSuccess("Session reset successful. New Base V0: " + (res.result?.base_v0 ?? "—"));
   window.dispatchEvent(new Event("session-reset"));
   try { localStorage.setItem("forex-ai-session-reset", res.result.session_id); } catch { /* Polling still refreshes tabs when storage is disabled. */ }
   onResetComplete();
  } catch (e) {
   setError(e instanceof Error?e:"RESET_FAILED");
  } finally {
   setBusy(false);
  }
 };

 return <div className="lc-overlay lc-account-overlay" role="presentation" onClick={e=>{if(e.target===e.currentTarget&&!busy)onClose();}}><section ref={dialogRef} tabIndex={-1} className="lc-detail" role="dialog" aria-modal="true" aria-label="System Configuration">
  <div className="lc-panel-title">05 / SYSTEM CONFIGURATION & CONTROLS <button disabled={busy} onClick={onClose} aria-label="Close"><X size={16}/></button></div>
  <div className="lc-modal-tab-bar">
   <button type="button" className={`lc-modal-tab-btn ${tab === "strategies" ? "is-active" : ""}`} onClick={()=>setTab("strategies")}><BarChart3 size={13}/> STRATEGIES</button>
   <button type="button" className={`lc-modal-tab-btn ${tab === "setup" ? "is-active" : ""}`} onClick={()=>setTab("setup")}><Settings size={13}/> FIRST RUN & SETTINGS</button>
   <button type="button" className={`lc-modal-tab-btn ${tab === "equity" ? "is-active" : ""}`} onClick={()=>setTab("equity")}><LineChart size={13}/> EQUITY & TRADES</button>
   {owner&&<button type="button" className={`lc-modal-tab-btn ${tab === "reset" ? "is-active" : ""}`} onClick={()=>setTab("reset")}><ShieldCheck size={13}/> SESSION & BASE RE-ANCHOR</button>}
   <button type="button" className={`lc-modal-tab-btn ${tab === "calendar" ? "is-active" : ""}`} onClick={()=>setTab("calendar")}><Activity size={13}/> ECONOMIC CALENDAR</button>
  </div>
  {tab === "strategies" ? (
   <div className="lc-config-strategies"><StrategyControls owner={owner} pollMs={config.layout.strategyPollMs} config={config} readiness={readiness}/></div>
  ) : tab === "setup" ? (
   <SetupConsole owner={owner} pollMs={config.layout.strategyPollMs}/>
  ) : tab === "equity" ? (
    <><EquityCurveAndTrades
      refreshRevision={equityRefresh}
     currency={status?.account?.identity?.currency || "USC"}
     baseV0={status?.account?.financials?.base_v0 ?? status?.metrics?.base_v0}
     currentBalance={status?.account?.financials?.balance}
     currentEquity={status?.account?.financials?.equity}
      onRefreshParent={onResetComplete}
      closeAllAction={owner && <button type="button" className="lc-equity-refresh-btn lc-equity-close-btn"
        onClick={() => setCloseAllOpen(true)}>CLOSE ALL</button>}
    />
    {owner && closeAllOpen && <CloseAllDialog onClose={() => setCloseAllOpen(false)} onReadback={() => {
      setEquityRefresh(value => value + 1);
      onResetComplete();
    }}/>}</>
  ) : tab === "reset" ? (
   <div style={{padding:"16px 20px 24px",background:"#070c12"}}>
    <h3 style={{fontSize:"13px",letterSpacing:"0.6px",color:"#00f2fe",margin:"0 0 8px"}}>RESET SESSION & BASE RE-ANCHOR (ĐỒNG BỘ MỐC VỐN $V_0$)</h3>
    <p style={{fontSize:"11px",color:"#9cb5c5",lineHeight:"1.5",margin:"0 0 14px"}}>Đưa dữ liệu phiên về mốc mới mà <strong>không cần restart hệ thống</strong>. Cập nhật mốc vốn gốc, đặt lại PnL phiên và tính toán lại Compound Level:</p>
    <div style={{display:"grid",gridTemplateColumns:"repeat(auto-fit, minmax(180px, 1fr))",gap:"10px",marginBottom:"16px"}}>
     <div className="lc-equity-stat-card"><small>CONNECTED ACCOUNT</small><strong style={{fontSize:"13px"}}>{status?.account?.identity?.login ?? "—"}</strong><span className="text-muted">{status?.account?.identity?.server ?? "—"} ({status?.account?.identity?.currency ?? "UNIT UNKNOWN"})</span></div>
     <div className="lc-equity-stat-card"><small>CURRENT BALANCE</small><strong>{cash(status?.account?.financials?.balance,status?.account?.identity?.currency)}</strong><span className="text-emerald">Broker real balance</span></div>
     <div className="lc-equity-stat-card"><small>CURRENT EQUITY</small><strong>{cash(status?.account?.financials?.equity,status?.account?.identity?.currency)}</strong><span className="text-emerald">Broker real equity</span></div>
     <div className="lc-equity-stat-card"><small>ACTIVE BASE V0</small><strong>{cash(status?.account?.financials?.base_v0,status?.account?.identity?.currency)}</strong><span className="text-amber">Compound Lv {status?.account?.financials?.level ?? "0"}</span></div>
    </div>
    <div style={{background:"#0b131c",padding:"12px 14px",borderRadius:"6px",border:"1px solid rgba(0,242,254,0.18)",marginBottom:"16px"}}>
     <div style={{fontSize:"10.5px",fontWeight:700,color:"#d8b4fe",marginBottom:"6px"}}>QUY TẮC BẢO TOÀN DỮ LIỆU:</div>
     <ul style={{fontSize:"11px",lineHeight:"1.6",color:"#9cb5c5",paddingLeft:"18px",margin:0}}>
      <li>Chỉ đặt lại PnL SESSION từ mốc này; UTC DAY giữ nguyên mốc UTC midnight (00:00 UTC).</li>
      <li>CONFIG / STRATEGIES: Shadow WR, simulated entries, outcomes, Shadow PnL và ranking bắt đầu phiên mới; chưa có outcome thì chưa xếp hạng.</li>
      <li>Lấy <strong>Balance hiện tại</strong> làm mốc vốn BASE ($V_0$) mới.</li>
      <li>Tính toán lại Compound Level bắt đầu từ <strong>LV 0</strong>.</li>
      <li>Bảo toàn nguyên vẹn 100% dữ liệu audit log, deals broker và kiểm soát rủi ro an toàn.</li>
     </ul>
    </div>
    <button type="button" disabled={busy||!status?.account?.identity} className="danger" onClick={()=>setConfirmResetFor(identityKey)}>{busy?"PROCESSING…":"RESET BASE"}</button>
    {confirmResetFor===identityKey&&<ResetConfirmDialog onCancel={()=>setConfirmResetFor(null)} onConfirm={()=>void submitReset()} busy={busy}/>}
    {error&&<OwnerErrorNotice error={error} fallback="Không thể đặt lại phiên giao dịch."/>}
    {success && <p style={{color:"#10e5b8",fontWeight:600,fontSize:"12px",marginTop:"10px"}}>{success}</p>}
   </div>
   ) : <EconomicCalendar/>}
 </section></div>;
}

type DiagnosticFeed={state:"loading"|"ready"|"error";data?:any;error?:unknown};

function SystemDiagnostics({status,readiness}:{status:LiveStatus|null;readiness:any}){
 const [graph,setGraph]=useState<DiagnosticFeed>({state:"loading"});
 const [orders,setOrders]=useState<DiagnosticFeed>({state:"loading"});
 useEffect(()=>{
  let active=true;
  // Independent feeds: one failing GET must not erase the other feed.
  void fetchData<any>("/api/graph?limit=55")
   .then(data=>{if(active)setGraph({state:"ready",data});})
   .catch(error=>{if(active)setGraph({state:"error",error});});
  void fetchData<any>("/api/orders")
   .then(data=>{if(active)setOrders({state:"ready",data});})
   .catch(error=>{if(active)setOrders({state:"error",error});});
  return()=>{active=false;};
 },[]);
 const reasons=Array.isArray(readiness?.reasons)?readiness.reasons as string[]:[];
 const orderRows:any[]=orders.state==="ready"&&Array.isArray(orders.data?.orders)?orders.data.orders:[];
 const graphNodes=graph.state==="ready"?graph.data?.summary?.visible_nodes:undefined;
 const graphEdges=graph.state==="ready"?graph.data?.summary?.visible_edges:undefined;
 return <div style={{padding:"16px",background:"#070c12"}}>
     <EconomicCalendar summaryOnly/>
      {status?.health.reasons.map(reason=><OwnerErrorNotice key={reason} error={reason} fallback="Cần kiểm tra trạng thái hệ thống."/>)}
     <div className="lc-detail-grid">
     <div style={{background:"#0a111a",padding:"12px",borderRadius:"6px",border:"1px solid rgba(0,242,254,0.15)"}}>
      <h3 style={{fontSize:"11px",color:"#00f2fe",margin:"0 0 6px"}}>GRAPH PROVENANCE</h3>
      {graph.state==="loading"&&<p role="status" style={{fontSize:"10px",color:"#7d98a8",margin:"0"}}>Đang tải graph provenance…</p>}
      {graph.state==="error"&&<OwnerErrorNotice error={graph.error} fallback="Không tải được graph provenance."/>}
      {graph.state==="ready"&&<>
       <p style={{fontSize:"10px",color:"#7d98a8",margin:"0 0 8px"}}>Nodes: {graphNodes??"SUMMARY UNAVAILABLE"} · Edges: {graphEdges??"SUMMARY UNAVAILABLE"}</p>
       {graphNodes===0&&<p role="status" style={{fontSize:"10px",color:"#7d98a8",margin:"0 0 8px"}}>NO GRAPH NODES OBSERVED</p>}
       {graph.data?.summary==null&&<p role="status" style={{fontSize:"10px",color:"#7d98a8",margin:"0 0 8px"}}>GRAPH SUMMARY NOT PROVIDED (feed loaded)</p>}
       <pre style={{background:"#05090e",padding:"8px",borderRadius:"4px"}}>{JSON.stringify(graph.data?.summary||{},null,2)}</pre>
      </>}
     </div>
     <div style={{background:"#0a111a",padding:"12px",borderRadius:"6px",border:"1px solid rgba(0,242,254,0.15)"}}>
      <h3 style={{fontSize:"11px",color:"#00f2fe",margin:"0 0 6px"}}>EXECUTION READINESS</h3>
       {!readiness
        ?<p role="status">Chưa tải được execution readiness.</p>
        :<div role="status">
          <p>{readiness.permission_ready?"Đã đủ quyền giao dịch":describeStatusReason(reasons[0],readiness.reason_details,"Chưa xác minh được quyền giao dịch.")}</p>
          {reasons.length>1&&<ul style={{margin:"6px 0 0",paddingLeft:"16px",fontSize:"10px",lineHeight:1.5}}>
           {reasons.slice(1).map(code=><li key={code}><code>{code}</code> — {describeStatusReason(code,readiness?.reason_details,"Chưa xác minh được lý do này.")}</li>)}
          </ul>}
          {reasons.length===0&&!readiness.permission_ready&&<p style={{fontSize:"10px",color:"#7d98a8"}}>Không có reason code; trạng thái chưa xác minh.</p>}
         </div>}
       <details><summary>Chi tiết kỹ thuật</summary>
        <pre style={{background:"#05090e",padding:"8px",borderRadius:"4px",maxHeight:"140px"}}>{JSON.stringify(readiness,null,2)}</pre>
       </details>
      <h3 style={{fontSize:"11px",color:"#00f2fe",margin:"10px 0 6px"}}>RECENT ORDER INTENTS</h3>
      {orders.state==="loading"&&<p role="status" style={{fontSize:"10px",color:"#7d98a8",margin:"0"}}>Đang tải order intents…</p>}
      {orders.state==="error"&&<OwnerErrorNotice error={orders.error} fallback="Không tải được order intents; graph provenance vẫn độc lập."/>}
      {orders.state==="ready"&&(orderRows.length===0
       ?<p role="status" style={{fontSize:"10px",color:"#7d98a8",margin:"0"}}>NO ORDER INTENTS OBSERVED</p>
       :<pre style={{background:"#05090e",padding:"8px",borderRadius:"4px",maxHeight:"140px"}}>{JSON.stringify(orderRows.slice(0,10).map((o:any)=>({symbol:o.symbol,state:o.state,side:o.side,updated:o.updated_at_utc})),null,2)}</pre>)}
     </div>
    </div>
   </div>;
}

type AutoUpdateState={
 supported:boolean;
 edition?:string;
 repository?:string;
 requires_token?:boolean;
 active_tag?:string|null;
 enabled:boolean;
 updating_now?:boolean;
 can_enable:boolean;
 blockers:string[];
 reason_details?:ReasonDetail[];
 schedule:string;
 next_elapse?:string|null;
 last_result?:string|null;
 last_receipt?:{status?:string;tag?:string;release_id?:string;reason?:string;reason_details?:ReasonDetail[]}|null;
 token_configured:boolean;
 unit_provisioned:boolean;
};

export function OwnerControlsModal({
onClose,controlScope,entryOk,killActive,armAllowed,emergencyAllowed,ownerControls,releaseError,readiness,status,setAction,onOpenConfig,
}:{
 onClose:()=>void;controlScope:string;entryOk:boolean;killActive:boolean;armAllowed:boolean;emergencyAllowed:boolean;ownerControls:boolean;releaseError:string;readiness:any;status:LiveStatus|null;setAction:(a:Control)=>void;onOpenConfig:()=>void;
}){
 const dialogRef=useDialogFocus<HTMLDivElement>({open:true,onClose});
 const [view,setView]=useState<"controls"|"logs"|"diagnostics">("controls");
 const [autoUpdate,setAutoUpdate]=useState<AutoUpdateState|null>(null);
 const [autoUpdateBusy,setAutoUpdateBusy]=useState(false);
 const [updateNowBusy,setUpdateNowBusy]=useState(false);
 const [autoUpdateNotice,setAutoUpdateNotice]=useState("");
  const [autoUpdateError,setAutoUpdateError]=useState<Error|string|{code:string;humanMessage?:string}>("");
 const [updateOperation,setUpdateOperation]=useState<UpdateOperation|null>(null);
 const updateOperationRef=useRef<UpdateOperation|null>(null);updateOperationRef.current=updateOperation;
 const entry=resolveEntryControlState({connected:status!=null,control:status?.control,readiness});
 const persistedArmed=status?.control.armed===true;
 const logsOpen=view==="logs";
 useEffect(()=>{
  if(!ownerControls)return;
  let cancelled=false;
  const apply=(v:AutoUpdateState)=>{
   if(cancelled)return;
   setAutoUpdate(v);
   const operation=updateOperationRef.current;
   if(operation?.phase==="running"){
    const resolved=resolveUpdateOperation(operation,v);
    if(resolved.phase!==operation.phase||resolved.detail!==operation.detail){
     updateOperationRef.current=resolved;
     setUpdateOperation(resolved);
    }
    const message=describeUpdateOperation(resolved);
    if(resolved.phase==="failed"||resolved.phase==="unverified"){
     setAutoUpdateNotice("");
     setAutoUpdateError({code:resolved.phase==="failed"?(resolved.detail||"SCHEDULED_UPDATE_FAILED"):"UPDATE_OUTCOME_UNVERIFIED",humanMessage:message});
    }else{
     setAutoUpdateError("");
     setAutoUpdateNotice(message);
    }
   }else if(!operation&&!v.updating_now){
    // A historical receipt is shown as history only; it never becomes this click's result.
    const history=describeLastReceipt(v.last_receipt);
    if(history)setAutoUpdateNotice(history);
   }
  };
  const load=()=>fetchData<AutoUpdateState>("/api/owner/auto-update").then(apply).catch(error=>{
   if(cancelled)return;
   const current=updateOperationRef.current;
   if(current?.phase==="running"){
    // A transport failure is not evidence, but it must not extend this request's
    // observation window either: expire at the deadline instead of polling forever.
    const expired=expireUpdateOperation(current);
    if(expired.phase!=="running"){
     updateOperationRef.current=expired;
     setUpdateOperation(expired);
     setAutoUpdateNotice("");
     setAutoUpdateError({code:"UPDATE_OUTCOME_UNVERIFIED",humanMessage:describeUpdateOperation(expired)});
     return;
    }
    setAutoUpdateNotice("Mất kết nối tạm thời khi đang chờ kết quả cập nhật; vẫn đang thử lại…");
    return;
   }
   setAutoUpdate(null);
   setAutoUpdateError(error instanceof Error?error:"AUTO_UPDATE_STATUS_UNAVAILABLE");
  });
  void load();
  const shouldPoll=Boolean(autoUpdate?.updating_now)||updateOperationRef.current?.phase==="running";
  if(!shouldPoll)return()=>{cancelled=true;};
  const timer=window.setInterval(()=>void load(),2500);
  return()=>{cancelled=true;window.clearInterval(timer);};
 },[ownerControls,autoUpdate?.updating_now,updateOperation?.phase]);
 const toggleAutoUpdate=async()=>{
  if(!ownerControls||autoUpdateBusy||updateNowBusy)return;
  const desired=!Boolean(autoUpdate?.enabled);
  setAutoUpdateBusy(true);
  setAutoUpdateError("");
  setAutoUpdateNotice("");
  try{
   await assertCurrentRelease();
   const response=await fetch("/api/owner/auto-update",{
    method:"POST",
    headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({enabled:desired}),
   });
   const res=await response.json().catch(()=>({}));
   if(!response.ok||res?.ok!==true||!res?.result)throw operatorRequestError(res,response.status,"AUTO_UPDATE_CONTROL_FAILED");
   setAutoUpdate(res.result as AutoUpdateState);
  }catch(e){
   setAutoUpdateError(e instanceof Error?e:"AUTO_UPDATE_CONTROL_FAILED");
  }finally{
   setAutoUpdateBusy(false);
  }
 };
 const runUpdateNow=async()=>{
  if(!ownerControls||autoUpdateBusy||updateNowBusy||autoUpdate?.updating_now)return;
  setUpdateNowBusy(true);
  setAutoUpdateError("");
  setAutoUpdateNotice("");
  try{
   await assertCurrentRelease();
   const response=await fetch("/api/owner/auto-update",{
    method:"POST",
    headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({action:"run_now"}),
   });
   const res=await response.json().catch(()=>({}));
   if(!response.ok||res?.ok!==true||!res?.result)throw operatorRequestError(res,response.status,"UPDATE_NOW_FAILED");
   const next=res.result as AutoUpdateState & {status?:string;latest_tag?:string;target_tag?:string;started_after_utc?:string};
   setAutoUpdate(next);
   const operation=startUpdateOperation(next);
   updateOperationRef.current=operation;
   setUpdateOperation(operation);
   const message=describeUpdateOperation(operation);
   if(operation.phase==="failed"||operation.phase==="unverified"){
    setAutoUpdateNotice("");
    setAutoUpdateError({code:operation.detail||"UPDATE_OUTCOME_UNVERIFIED",humanMessage:message});
   }else{
    setAutoUpdateError("");
    setAutoUpdateNotice(message);
   }
  }catch(e){
   setAutoUpdateError(e instanceof Error?e:"UPDATE_NOW_FAILED");
  }finally{
   setUpdateNowBusy(false);
  }
 };
 const updatingNow=Boolean(autoUpdate?.updating_now)||updateOperation?.phase==="running";
 const updateBlocker=autoUpdate?.blockers?.[0];
 const autoUpdateSummary=!ownerControls
  ?"Owner access required"
  :updateOperation
   ?describeUpdateOperation(updateOperation)
   :autoUpdateNotice
    ?autoUpdateNotice
   :!autoUpdate
     ?"Chưa đọc được trạng thái cập nhật."
    :updatingNow
      ?"Đang cài bản cập nhật đã xác minh…"
     :autoUpdate.enabled
      ?`Enabled · ${autoUpdate.schedule}${autoUpdate.next_elapse?` · Next: ${autoUpdate.next_elapse}`:""}`
      :!autoUpdate.can_enable
       ?describeStatusReason(updateBlocker,autoUpdate.reason_details,"Chưa thể bật cập nhật tự động.")
       :`Disabled · ${autoUpdate.schedule}`;
 return <div className="lc-overlay" role="presentation" onClick={e=>{if(e.target===e.currentTarget)onClose();}}>
   <section ref={dialogRef} tabIndex={-1} className={"lc-dialog lc-owner-controls-dialog"+(view==="controls"?"":` is-${view}`)} role="dialog" aria-modal="true" aria-label="09 / OWNER CONTROLS">
   <div className="lc-panel-title">
    <span>09 / OWNER CONTROLS</span>
    <span title={entry.detail} data-entry-state={entry.state}>{controlScope==="VIEWER"?"LAN VIEW ONLY":controlScope!=="OWNER"?"SCOPE UNVERIFIED":entry.label}</span>
    <button type="button" onClick={onClose} aria-label="Close"><X size={16}/></button>
   </div>
   <div style={{padding:"16px 20px"}}>
    <div className="lc-control-row" style={{marginBottom:"16px"}}>
     <button disabled={!armAllowed||persistedArmed} aria-pressed={persistedArmed} onClick={()=>{onClose();setAction("arm");}}><ShieldCheck size={14}/> ARM</button>
     <button disabled={!emergencyAllowed} aria-pressed={!persistedArmed} onClick={()=>{onClose();setAction("disarm");}}><ShieldOff size={14}/> DISARM</button>
     <button disabled={!emergencyAllowed||killActive} aria-pressed={killActive} className="danger" onClick={()=>{onClose();setAction("kill");}}><AlertTriangle size={14}/> KILL</button>
     {killActive&&<button disabled={!emergencyAllowed} onClick={()=>{onClose();setAction("unkill");}}><ShieldOff size={14}/> UNKILL</button>}
     <button disabled={!ownerControls} onClick={()=>{onClose();onOpenConfig();}}><Settings size={14}/> CONFIG</button>
     <button disabled={!ownerControls} aria-pressed={logsOpen} onClick={()=>setView(logsOpen?"controls":"logs")}><Activity size={14}/> {logsOpen?"BACK":"LOGS"}</button>
     <button aria-pressed={view==="diagnostics"} onClick={()=>setView(view==="diagnostics"?"controls":"diagnostics")}><Activity size={14}/> SYSTEM DIAGNOSTICS</button>
    </div>
    {logsOpen ? <SystemLogs/> : view==="diagnostics" ? <SystemDiagnostics status={status} readiness={readiness}/> : <>
      <div className={"lc-readiness "+(entry.canOpenOrders?"is-ready":"is-blocked")} role="status" data-entry-state={entry.state} title={entry.detail}>
       <b>ENTRY CONTROL</b>
       <span>{entry.label} · {entry.canOpenOrders?"có thể mở lệnh khi tín hiệu đạt":entry.detail}</span>
      </div>
      <div className={"lc-readiness "+(readiness?.permission_ready?"is-ready":"is-blocked")} role="status" title={ownerErrorCode(readiness?.reasons?.[0])}>
      <b>EXECUTION</b>
       <span>{readiness?.permission_ready?"Đã đủ quyền giao dịch":describeStatusReason(readiness?.reasons?.[0],readiness?.reason_details,readiness?"Chưa đủ điều kiện gửi lệnh.":"Chưa xác minh được quyền giao dịch.")}</span>
     </div>
      <div className={"lc-readiness lc-auto-update-bar "+(autoUpdate?.enabled?"is-ready":autoUpdate&&!autoUpdate.can_enable?"is-blocked":"")} role="status" title={ownerErrorCode(updateBlocker)||autoUpdateSummary}>
      <b>AUTO UPDATE</b>
      <span>{autoUpdateSummary}</span>
      <div className="lc-auto-update-actions">
       <button
        type="button"
        className={"lc-auto-update-btn"+(autoUpdate?.enabled?" is-on":"")}
        aria-label="Scheduled Auto Update"
        aria-pressed={Boolean(autoUpdate?.enabled)}
        disabled={!ownerControls||Boolean(releaseError)||autoUpdateBusy||updateNowBusy||updatingNow||Boolean(autoUpdate&&!autoUpdate.enabled&&!autoUpdate.can_enable)}
        onClick={()=>void toggleAutoUpdate()}
       >
        <RefreshCw size={12}/> {autoUpdateBusy?"SAVING…":autoUpdate?.enabled?"ON":"OFF"}
       </button>
       <button
        type="button"
        className="lc-auto-update-btn lc-update-now-btn"
        aria-label="Update Now"
        disabled={!ownerControls||Boolean(releaseError)||autoUpdateBusy||updateNowBusy||updatingNow||Boolean(autoUpdate&&!autoUpdate.can_enable)}
        onClick={()=>void runUpdateNow()}
       >
        <RefreshCw size={12}/> {updateNowBusy||updatingNow?"UPDATING…":"UPDATE NOW"}
       </button>
      </div>
     </div>
     {autoUpdateError&&<OwnerErrorNotice className="lc-auto-update-error" error={autoUpdateError} fallback="Không thể hoàn tất yêu cầu cập nhật."/>}
    </>}
   </div>
  </section>
 </div>;
}

export function LiveCockpit(){
 const [status,setStatus]=useState<LiveStatus|null>(null),[regimes,setRegimes]=useState<ObservationFeed<RegimeDecision>>({state:"loading"}),
  [confluence,setConfluence]=useState<ObservationFeed<Alignment>>({state:"loading"}),[watch,setWatch]=useState<Record<string,Watch>>({}),
  [selected,setSelected]=useState("BTCUSD"),[clock,setClock]=useState(Date.now()),[stream,setStream]=useState("CONNECTING"),
  [configOpen,setConfigOpen]=useState(false),
  [controlsOpen,setControlsOpen]=useState(false),
  [configInitialTab,setConfigInitialTab]=useState<"strategies"|"equity"|"setup">("strategies"),
  [action,setAction]=useState<Control|null>(null),[error,setError]=useState("");
 // Viewer state must never become owner just because the viewer capability request failed.
  // Owner can be reached via verified authenticated HTTPS capability or a loopback SSH forward.
  const [controlScope,setControlScope]=useState<"CHECKING"|"VIEWER"|"OWNER"|"UNVERIFIED">("CHECKING");
  const [ownerTunnel,setOwnerTunnel]=useState(false);
  const [portalVersion,setPortalVersion]=useState<string|null>(null);
  const [readiness,setReadiness]=useState<any>(null);
  const lanViewer=controlScope==="VIEWER";
  const ownerControls=controlScope==="OWNER"&&status!=null;
  const releaseError=useReleaseCheck();
  const emergencyAllowed=canEmergencyControl(controlScope);
  const armAllowed=canArmControl(controlScope,status!=null,releaseError,readiness);
  useEffect(()=>{
   let cancelled=false;
   void fetchData<unknown>("/api/lan-capabilities").then(v=>{
    if(!cancelled){const scope=capabilityScope(v,window.location.origin);setControlScope(scope);setOwnerTunnel(scope==="OWNER");setPortalVersion(scope==="OWNER"?capabilityVersion(v):null);}
    }).catch(e=>{if(!cancelled)setControlScope(loopbackOwner()&&isHttpError(e,404)?"OWNER":"UNVERIFIED");});
   return()=>{cancelled=true};
  },[]);
  const {config}=useUIConfig();
  const isWeekend=[0,6].includes(new Date(clock).getUTCDay());
  const goldBrokerSym=watch["XAUUSD"]?.quote?.broker_symbol||status?.ticks?.symbols?.find(s=>String(s).toUpperCase().startsWith("XAUUSD"));
  const goldIs247=Boolean(goldBrokerSym&&String(goldBrokerSym).toUpperCase().includes("247"));
  const eligibleSymbols=isWeekend?(goldIs247?weekendGoldSymbols:weekendWatchSymbols):watchSymbols;
  useEffect(()=>{
   if(!config.marketStream.autoRotate||eligibleSymbols.length<2)return;
   const id=window.setInterval(()=>{
    if(!document.hidden){
     setSelected(prev=>{
      const curIndex=eligibleSymbols.indexOf(prev);
      if(curIndex<0)return eligibleSymbols[0];
      if(eligibleSymbols.length<=1)return eligibleSymbols[0];
      return eligibleSymbols[(curIndex+1)%eligibleSymbols.length];
     });
    }
   },config.marketStream.rotateMs);
   return()=>window.clearInterval(id);
  },[config.marketStream.autoRotate,config.marketStream.rotateMs,isWeekend,eligibleSymbols]);
  useEffect(()=>{
   if(!eligibleSymbols.includes(selected))setSelected(eligibleSymbols[0]);
  },[eligibleSymbols,selected]);

 const [orbital,setOrbital]=useState<OrbitalNode[]>([]);


 const onMeteor=useCallback((fingerprint:string,asset:NewsAsset,meta?:NewsMeteorMeta)=>{
  if(!meta?.macroPass1||!meta.direction||meta.direction==="NONE")return;
  const symbol=asset==="xau"?"XAUUSD":"BTCUSD";
  const meteorId=meta.meteor_id||`macro:${meta.news_id||fingerprint}:${asset}`;
  window.dispatchEvent(new CustomEvent("forex-ai:macro-meteor",{
   detail:{
    id:meteorId,
    meteor_id:meteorId,
    macro_flow_id:meta.macro_flow_id||`${meta.news_id||fingerprint}:${symbol}`,
    news_id:meta.news_id||fingerprint,
    kind:"news",
    symbol,
    side:meta.direction,
    label:`MACRO #1 ${meta.direction}`,
    verdict:meta.direction,
    confidence:meta.direction_confidence??null,
    impact_score:meta.impact_score??null,
    direction_confidence:meta.direction_confidence??null,
    headline:meta.headline,
    stage:"PASS1_APPROVED",
    occurred_at:meta.reviewed_at||new Date().toISOString(),
   },
  }));
 },[]); // Macro V2 Pass 1 triggers meteor ingress from 04 / NEWS into 01 / ORBITAL (deduped by meteor_id).
 useEffect(()=>{
  let disposed=false;
  const accept=(response:OrbitalResponse)=>{
   if(disposed||response.source!=="forex_ai_orbital_audit"||!Array.isArray(response.nodes))return;
   const nodes=response.nodes.slice(0,400);
setOrbital(nodes);
  };
  // Server delivers changes immediately on the bounded read-only audit stream.
  const s=new EventSource("/api/stream/orbital");
  let fallbackTimer:number|undefined;
  const fallback=()=>{void fetchData<OrbitalResponse>("/api/orbital").then(accept).catch(()=>{/* Keep last observed graph. */})};
  s.addEventListener("orbital",(event:MessageEvent)=>{try{accept(JSON.parse(event.data) as OrbitalResponse)}catch{return /* Ignore malformed display telemetry. */}});
  s.onopen=()=>{if(fallbackTimer!==undefined){clearInterval(fallbackTimer);fallbackTimer=undefined}};
  s.onerror=()=>{if(fallbackTimer===undefined){fallback();fallbackTimer=window.setInterval(fallback,6000)}};
  return()=>{disposed=true;s.close();if(fallbackTimer!==undefined)clearInterval(fallbackTimer)};
 },[]);
 const seq=useRef<Record<string,number>>({});
 const streamEpoch=useRef<string|null>(null);
 const tickReceipts=useRef<Record<string,number>>({});
 const [tickHistory,setTickHistory]=useState<Record<string,TickHistoryStatus>>({});
 const activeRefresh=useRef<ReturnType<typeof refreshQueue>|null>(null);
 const refresh=useCallback(()=>activeRefresh.current?.request(true),[]);
 useEffect(()=>{
  const queue=refreshQueue(async (current,signal)=>{
  const [r,c,s,ready]=await Promise.allSettled([
   fetchData<RegimeResponse>("/api/regimes",signal),
   fetchData<{source:string;observations:Alignment[]}>("/api/condition-confluence",signal),
   fetchData<LiveStatus>("/api/status",signal),fetchData<any>("/api/execution-readiness",signal),
  ]);
  if(!current())return;
  setReadiness(ready.status==="fulfilled"?ready.value:null);
  if(s.status==="fulfilled"){setStatus(s.value);setError("")}else{setStatus(null);setError("Không tải được trạng thái hệ thống.")}
  setRegimes(r.status==="fulfilled"&&r.value?.source==="forex_ai_regime_audit"&&Array.isArray(r.value.regimes)?{state:"ready",rows:r.value.regimes}:{state:"error"});
  setConfluence(c.status==="fulfilled"&&c.value?.source==="forex_ai_condition_confluence"&&Array.isArray(c.value.observations)?{state:"ready",rows:c.value.observations}:{state:"error"});
  });
  activeRefresh.current=queue;
  queue.request();
  const poll=setInterval(()=>queue.request(),5000),timer=setInterval(()=>setClock(Date.now()),1000);
  return()=>{queue.dispose();activeRefresh.current=null;clearInterval(poll);clearInterval(timer)}},[]);
  const [latency,setLatency]=useState<Record<string,{sourceP50:number;sourceP95:number;transportP95:number;clockSkew:boolean}>>({});
 useEffect(()=>{
  const s=new EventSource("/api/stream/ticks");
  const pending=new Map<string,Quote[]>();
  const samples=new Map<string,{source:number[];transport:number[]}>();
  let frame=0,disposed=false,lastTelemetry=0,snapshotCursor=0;
  const percentile=(v:number[],pct:number)=>{
   const sorted=[...v].sort((a,b)=>a-b);
   return Math.round(sorted[Math.min(sorted.length-1,Math.ceil(sorted.length*pct)-1)]||0);
  };
  const flush=()=>{
   frame=0;if(disposed||!pending.size)return;
   const batch=new Map(pending);pending.clear();
   setWatch(old=>{
    const next={...old};
    for(const [symbol,quotes] of batch){
     const prev=old[symbol];
     next[symbol]={quote:quotes[quotes.length-1],
      // Equal-millisecond broker ticks can have different prices/IDs.
      history:[...(prev?.history||[]),...quotes].slice(-160)};
    }
    return next;
   });
   if(performance.now()-lastTelemetry>=800){
    lastTelemetry=performance.now();
    setLatency(old=>{
     const next={...old};
     for(const [symbol,v] of samples){
      if(v.source.length)next[symbol]={
       sourceP50:percentile(v.source,.5),sourceP95:percentile(v.source,.95),
       transportP95:percentile(v.transport,.95),
       clockSkew:v.transport.some(n=>n < -2000)};
     }
     return next;
    });
   }
  };
  const slotFor=watchSlotForSymbol;
  const accept=(raw:Quote,receipt:number|undefined=performance.now())=>{
   const slot=slotFor(raw.symbol);
   const v={...raw,symbol:slot,broker_symbol:raw.symbol};
    if(!watchSymbols.includes(v.symbol)||!Number.isFinite(v.broker_time_ms)||
       !Number.isFinite(v.bid)||!Number.isFinite(v.ask)||v.bid<=0||v.ask<v.bid)return;
   if(v.id&&v.id<=(seq.current[v.symbol]||0))return;
   seq.current[v.symbol]=v.id||seq.current[v.symbol]||0;
   if(receipt!==undefined)tickReceipts.current[v.symbol]=receipt;
   const q=pending.get(v.symbol)||[];q.push(v);pending.set(v.symbol,q);
   const m=samples.get(v.symbol)||{source:[],transport:[]};
   m.source.push(Math.max(0,v.age_at_receive_ms||0));
   m.transport.push(Date.now()-v.received_ms);
   if(m.source.length>180){m.source.shift();m.transport.shift();}
   samples.set(v.symbol,m);
   if(document.hidden){if(frame)cancelAnimationFrame(frame);flush();}
   else if(!frame)frame=requestAnimationFrame(flush); // 1 React update per display frame.
  };
  s.onopen=()=>setStream("CONNECTED");s.onerror=()=>setStream("RECONNECTING");
  s.addEventListener("tick",(e:MessageEvent)=>{try{accept(JSON.parse(e.data) as Quote)}catch{return /* Keep the last valid quote. */}});
   s.addEventListener("tick_history",(e:MessageEvent)=>{
    try{
     const item=JSON.parse(e.data) as TickHistoryStatus & {id:number};
     const slot=slotFor(item.symbol);
     if(item.id<=snapshotCursor||!watchSymbols.includes(slot))return;
     setTickHistory(old=>({...old,[slot]:item}));
    }catch{return /* Keep the last known read state. */}
   });
   const acceptSnapshot=(obj:TickSnapshot)=>{
    if(obj.stream_epoch&&obj.stream_epoch!==streamEpoch.current){
     streamEpoch.current=obj.stream_epoch;seq.current={};pending.clear();samples.clear();
     tickReceipts.current={};setWatch({});
    }
    snapshotCursor=obj.latest_id??0;
    setTickHistory(Object.fromEntries((obj.history_status??[]).map(item=>[slotFor(item.symbol),item])));
    setStream(obj.stream_state||"CONNECTING");
    for(const q of (obj.history||obj.quotes||[]))if(q.type==="tick")accept(q,
     snapshotReceipt(q.received_ms,obj.server_now_ms,performance.now())??NaN);
   };
   s.addEventListener("snapshot",(e:MessageEvent)=>{try{acceptSnapshot(JSON.parse(e.data))}catch{return /* Keep the last valid snapshot. */}});
   s.addEventListener("gap",(e:MessageEvent)=>{
   try{const obj=JSON.parse(e.data);
    // New SSE process restarts IDs from 1. Old IDs must never freeze the UI.
    if(obj.reason==="STREAM_RESTART"){seq.current={};pending.clear();samples.clear();}
    if(obj.reason==="CLIENT_BUFFER_OVERRUN"){seq.current={};pending.clear();}
     if(obj.snapshot)acceptSnapshot(obj.snapshot);
     else setStream("DATA GAP");
   }catch{setStream("DATA GAP");}

  });
  s.addEventListener("health",(e:MessageEvent)=>{try{setStream(JSON.parse(e.data).state||"CONNECTING")}catch{setStream("UNAVAILABLE")}});
  const resume=()=>{if(!document.hidden){cancelAnimationFrame(frame);flush()}};
  document.addEventListener("visibilitychange",resume);
  return()=>{disposed=true;cancelAnimationFrame(frame);document.removeEventListener("visibilitychange",resume);s.close()};
 },[]);
 const current=watch[selected]||{quote:null,history:[]};
 const quote=current.quote;
 const liveBySymbol=Object.fromEntries(watchSymbols.map(symbol=>{
  const q=watch[symbol]?.quote;
  return [symbol,tickLiveWithHistory(twoLayerTickLive(tickReceipts.current[symbol],performance.now(),q?.age_at_receive_ms,q?.broker_time_ms),tickHistory[symbol]?.state)];
 }));
 const tickLive=liveBySymbol[selected];
 const matchesSelected=(v:{symbol:string})=>watchSlotForSymbol(v.symbol)===selected;
 const latest=regimes.state==="ready"?regimes.rows.find(matchesSelected):undefined;
 const alignment=confluence.state==="ready"?confluence.rows.find(matchesSelected):undefined;
 const side=confluence.state==="loading"?"LOADING":confluence.state==="error"?"UNAVAILABLE":!alignment?"WAITING FOR OBSERVATION":alignment.side?.trim()||"NO SIDE";
 const regimeFallback=regimes.state==="loading"?"LOADING":"UNAVAILABLE";
 const selectedProvenance=resolveSymbolProvenance(selected,(quote as Quote & {broker_symbol?:string}|null)?.broker_symbol??latest?.symbol);
  const regimeAgeMs=latest?Date.parse(latest.observed_at):NaN;
  const observationFresh=!!latest&&Number.isFinite(regimeAgeMs)&&clock-regimeAgeMs>=-60000&&clock-regimeAgeMs<600000;
  const marketClosed=!isWeekend&&(selected==="XAUUSD"||selected==="EURUSD")&&!tickLive&&(
   latest?.market_state==="OFF_SESSION");
  const marketLabel=tickHistory[selected]?.state==="READ_ERROR"?"HISTORY ERROR":tickLive?"LIVE":marketClosed?"OFF SESSION":quote!=null?"STALE":tickHistory[selected]?.state==="NO_NEW_TICKS"?"NO NEW TICKS":"NO TICKS";
  const marketActive=latest?.market_state==="ACTIVE";
  const h1Fresh=observationFresh&&marketActive&&latest?.h1_age_seconds!=null&&latest.h1_age_seconds>=0&&latest.h1_age_seconds<10800;
  const d3Reviewed=h1Fresh&&(latest?.decision_state==="REVIEWED"||latest?.d3_state==="REVIEWED")&&latest?.model_regime!=null;
  const conf=d3Reviewed&&latest?.confidence!=null&&Number.isFinite(latest.confidence)?limit(latest.confidence):null;
  const probability=d3Reviewed&&latest?.choice_probability!=null&&Number.isFinite(latest.choice_probability)?limit(latest.choice_probability):null;
  // Decision observation confidence is NOT a calibrated win probability or trading authority.
  const regimeLevel=conf==null?null:Math.min(5,Math.max(0,Math.round(conf*5)));

  const d3Label=d3Reviewed?latest?.model_regime:regimeFallback;
  const modelBadgeName=(latest?.model_name||"DECISION").toUpperCase();
  const signal=useMemo(()=>tickDynamics(current.history,tickLive),[current.history,tickLive]);
 const signalSubtitle='';
 const financeOk=status?.account.financial_state==="LIVE"&&status.account.financials!=null;
 const acct=financeOk?status?.account.financials:null;
 const estFloating=(()=>{
  const positions=acct?.open_positions;
  if(!financeOk||!status?.account.identity||!Array.isArray(positions)||!positions.length)return null;
  let total=0;
  for(const position of positions){
   const symbol=canonicalSymbol(position.symbol);
   const q=watch[symbol]?.quote;
   if(!q||q.broker_symbol!==position.symbol||!liveBySymbol[symbol])return null;
   const {tick_size,tick_value_profit,tick_value_loss,volume,price_open,side,swap}=position;
   if(tick_size==null||tick_value_profit==null||tick_value_loss==null||(side!=="BUY"&&side!=="SELL"))return null;
   if(![tick_size,tick_value_profit,tick_value_loss,volume,price_open].every(v=>Number.isFinite(v)&&v>0))return null;
   const mark=side==="BUY"?q.bid:q.ask;
   if(!Number.isFinite(mark)||mark<=0)return null;
   const delta=side==="BUY"?mark-price_open:price_open-mark;
   total+=delta/tick_size*(delta>=0?tick_value_profit:tick_value_loss)*volume+(swap??0);
  }
  return Number.isFinite(total)?Math.round(total*100)/100:null;
 })();
 const scanner=status?.services.find(s=>s.name==="candidate-scan"&&s.status==="failed");

 const healthReasons=[...(status?.health.reasons??[]),...(scanner?["CANDIDATE_SCANNER_FAILED"]:[])];
 const riskBlocked=healthReasons.some(v=>v.startsWith("UNPROTECTED_POSITION")||v==="UNRESOLVED_EXECUTION_INTENTS");
 const brokerOnlyStale=healthReasons.length===1&&healthReasons[0]==="BROKER_EQUITY_STALE";
 const systemOk=Boolean(status?.health.healthy)&&!scanner;
 const systemState=!status?"STATUS UNKNOWN":riskBlocked?"RISK BLOCKED":brokerOnlyStale?"BROKER DATA STALE":systemOk?"SYSTEM ONLINE":"SYSTEM DEGRADED";
 const systemTone=systemOk?"ok":brokerOnlyStale?"warn":"bad";
 const entryOk=Boolean(status?.control.entries_allowed_by_control&&status.control.execution_enabled);
 return <div className={"lc-root"+(config.effects.reducedMotion==="always"?" lc-effects-paused":config.effects.reducedMotion==="never"?" lc-allow-motion":"")} style={{"--control-column":Math.max(config.layout.controlColumnPx,14*config.signalMatrix.cellPx+13*config.signalMatrix.gapPx+32)+"px","--cockpit-font":config.layout.baseFontPx+"px","--panel-font":config.layout.headerFontPx+"px","--gauge-tween":config.dynamics.tweenMs+"ms"} as React.CSSProperties}>
  <header className="lc-header">
   <div className="lc-logo"><img className="lc-logo-mark" src={brandLogo} width={32} height={32} alt=""/><div><strong>FOREX-AI <em>/ COMMAND CENTER</em></strong><small>LIVE TRADING COCKPIT · {portalVersion||status?.release.version||"—"}</small></div></div>
   <div className="lc-header-right">
    <span role="status" title={healthReasons.length?healthReasons.join(" · "):systemState} className={"lc-chip "+systemTone}>● {systemState}</span>
    <span className={stream==="CONNECTED"?"lc-chip ok":"lc-chip warn"}>● TICK LINK {stream}</span>
    <span className="lc-clock">{nowDate()}</span><button onClick={()=>void refresh()} aria-label="Refresh"><RefreshCw size={15}/></button>
    <button onClick={()=>setControlsOpen(true)} className="lc-owner-controls-btn" aria-label="Owner Controls" title="09 / OWNER CONTROLS"><ShieldCheck size={15}/> <span>09 / OWNER CONTROLS</span></button>
   </div>
  </header>
  <section className="lc-finance">
    <AccountSummary status={status} floatingPnl={estFloating} onClick={()=>{setConfigInitialTab("equity");setConfigOpen(true);}}/>
    <TickStreamChart watch={watch} liveBySymbol={liveBySymbol}/>
    <div className="lc-fin-card lc-stream-card">
     <small><span>MARKET STREAM</span> <em className={stream==="CONNECTED"?"lc-green":"lc-gold"}>● {stream}</em></small>
     <div className="lc-ticker-list">
      {watchSymbols.map(symbol=>{const q=watch[symbol]?.quote;const live=liveBySymbol[symbol];const dynamics=tickDynamics(watch[symbol]?.history??[],live);const label=watchDisplayLabel(symbol,q?.broker_symbol);
       return <button key={symbol} data-broker-symbol={q?.broker_symbol||symbol} title={`${q?.broker_symbol??symbol}${tickHistory[symbol]?.state==="READ_ERROR"?" · HISTORY ERROR":tickHistory[symbol]?.state==="NO_NEW_TICKS"?" · NO NEW TICKS":""}`} type="button" onClick={()=>setSelected(symbol)} className={selected===symbol?"lc-ticker selected":"lc-ticker"}>
        <b>{label}</b><strong>{q?nfmt(q.bid,symbolDp(symbol)):"—"}</strong><SignalDot active={live} onMs={config.dynamics.blinkOnMs} offMs={config.dynamics.blinkOffMs} reduced={config.effects.reducedMotion}/>
        <span className="lc-stream-gauge" title="Measured tick Bull/Bear" role="meter" aria-label={symbol+" tick Bull Bear"} aria-valuemin={-1} aria-valuemax={1} aria-valuenow={dynamics.bull??undefined} aria-valuetext={dynamics.bull==null?"Unavailable":dynamics.bull.toFixed(2)}><i style={{left:((Math.min(dynamics.bull??0,0)+1)*50)+"%",width:(Math.abs(dynamics.bull??0)*50)+"%",opacity:dynamics.bull==null?0:1}}/></span>
       </button>;
      })}
     </div>
     {false&&latency[selected]&&<div className="lc-latency" role="status" title="Broker to collector latency is measured server-side. SSE to browser uses approximate wall-clock time; unsynchronized clocks can skew it.">
      <span>MT5→COL p50 <b>{latency[selected].sourceP50}ms</b></span>
      <span>p95 <b>{latency[selected].sourceP95}ms</b></span>
      <span>SSE→UI p95 <b>{latency[selected].clockSkew?"CLOCK?":"≈"+latency[selected].transportP95+"ms"}</b></span>
     </div>}
    </div>
   </section>
   <main className="lc-main">
     <ExecutionWorkflow key={JSON.stringify(status?.account.identity??null)}/>
    <section className="lc-panel lc-stage">
     <div className="lc-panel-title"><span>01 / ORBITAL METEOR GRAPH</span></div>
     <Suspense fallback={<div className="lc-orbital-gpu-fallback">INITIALIZING METEOR SKY…</div>}><OrbitalGraph nodes={orbital} config={config} reportReceipts={ownerControls}/></Suspense>
    </section>
    <NewsTerminal config={config.news} onMeteor={onMeteor}/>
    <div className="lc-right-stack">
     <section className="lc-panel lc-dynamics">
      <div className="lc-panel-title" title={selectedProvenance.aliased?`${selectedProvenance.canonical} · broker: ${selectedProvenance.broker}`:selectedProvenance.canonical}><span>02 / QUANT + AI DECISION</span><span>{selected} · {marketLabel}</span></div>
      <div className="lc-regime-head"><div><strong>QUANT · {observationFresh?latest?.quant_regime||"UNCERTAIN":regimeFallback}</strong></div><div><strong>{modelBadgeName} · {d3Label}</strong></div></div>
       <div className="lc-gauges">
        <Gauge config={config} active={d3Reviewed} name="AI LEVEL" value={regimeLevel} max={5}/>
        <Gauge config={config} active={d3Reviewed} name="CONFIDENCE" value={conf}/>
        <Gauge config={config} active={d3Reviewed} name="AI CHOICE" value={probability}/>
        <Gauge config={config} active={tickLive&&signal.bull!=null} subtitle={signalSubtitle} name="BULL / BEAR" value={signal.bull} min={-1} max={1}/>
       <Gauge config={config} active={tickLive&&signal.momentum!=null} subtitle={signalSubtitle} name="MOMENTUM" value={signal.momentum}/>
       <Gauge config={config} active={tickLive&&signal.volatility!=null} subtitle={signalSubtitle} name="VOLATILITY" value={signal.volatility}/>
      </div>
      <div className="lc-score-line" title="Observed condition alignment across strategies, not a trade approval score"><span>CONFLUENCE</span><b>{alignment?.score??"—"} / 100</b><span>{side}</span></div>
     </section>
     <SignalMatrix config={config.signalMatrix} symbols={watchSymbols} histories={Object.fromEntries(watchSymbols.map(symbol=>[symbol,watch[symbol]?.history??[]]))} liveTicks={Object.fromEntries(watchSymbols.map(symbol=>[symbol,watch[symbol]?.quote??null]))} clock={clock} stream={stream} tickLiveBySymbol={liveBySymbol}/>
     <SupernovaHistory limit={config.layout.historyLimit} pollMs={config.layout.strategyPollMs} config={config}/>
    </div>
   </main>
   <footer className="lc-footer"><span className="lc-private-telemetry"><ObservationHealth/></span><span>{portalVersion||status?.release.version||"—"} · {controlScope==="VIEWER"?"AUTHENTICATED LAN VIEWER":controlScope==="OWNER"?(ownerTunnel?"AUTHENTICATED OWNER":"PRIVATE SSH"):"CONTROL SCOPE UNVERIFIED"}</span><span>{error||""} {(lanViewer||ownerTunnel)&&<button className="lc-lan-logout" onClick={async()=>{try{const r=await fetch("/lan/logout",{method:"POST",credentials:"same-origin"});if(!r.ok)throw Error("LOGOUT REJECTED");window.location.assign("/lan/login");}catch{setError("Chưa xác nhận được việc đăng xuất.")}}}>LOG OUT</button>}</span></footer>
   {releaseError&&<div role="status" className="lc-danger">{ownerMessage(releaseError,"Không xác minh được phiên bản đang chạy.")} <button type="button" onClick={()=>window.location.reload()}>RELOAD</button></div>}
   <ControlDialog action={action} onClose={()=>setAction(null)} onComplete={()=>void refresh()}/>
   {controlsOpen&&<OwnerControlsModal onClose={()=>setControlsOpen(false)} controlScope={controlScope} entryOk={entryOk} killActive={Boolean(status?.control.kill_switch)} armAllowed={armAllowed} emergencyAllowed={emergencyAllowed} ownerControls={ownerControls} releaseError={releaseError} readiness={readiness} status={status} setAction={setAction} onOpenConfig={()=>{setConfigInitialTab("strategies");setConfigOpen(true);}}/>}
   {configOpen&&<ConfigDialog onClose={()=>setConfigOpen(false)} onResetComplete={()=>{void refresh();}} status={status} readiness={readiness} owner={ownerControls&&!releaseError} config={config} initialTab={configInitialTab}/>}
 </div>;
}
