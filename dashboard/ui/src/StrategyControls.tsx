import {deriveInstanceTruth,formatAckStatusLabel,shouldAcceptPolledState,groupPackageCatalog} from "./instance-truth";
import {configuredSymbols, strategyScope, strategyDisplayName, TITLES} from "./strategy-presentation";
export {TITLES} from "./strategy-presentation";
import {releaseHeaders} from "./release";
import {OperatingProfileEditor} from "./OperatingProfileEditor";
import {useCallback,useEffect,useRef,useState} from "react";
import type {ExecutionReadinessPayload,PortfolioComplianceResponse,StrategyControlItem,StrategyControlsState as State,StrategyPackageCatalog} from "./types";
import type {UIConfig} from "./ui-config";
type Strategy=StrategyControlItem & {latest_candidate_risk?:null|{at:string;symbol:string;risk_approved:boolean|null;risk_reasons:string[];result:"RISK_APPROVED"|"RISK_BLOCKED"|"RISK_NOT_EVALUATED"}};
type Rank={strategy_id:string;instance_id?:string;rank:number|null;net_pnl:number|null;closed:number;wins:number;losses:number;pending:number;excluded:number;shadow_orders?:number;shadow_wr?:number|null;shadow_closed?:number;shadow_signals?:number};
type Ranking={aggregation_scope?:string;source:string;as_of:string;next_update_at:string;currency:string|null;status:string;window_seconds:number;history_scope?:string;effective_start_at?:string|null;session_started_at?:string|null;strategies:Rank[];instances?:Rank[]};
type LifecycleAction="add"|"pause"|"resume"|"remove"|"retire"|"upgrade"|"uninstall";
type PackageRow=StrategyPackageCatalog["packages"][number];
type LifecycleInstance=NonNullable<PackageRow["instances"]>[number];
type LifecycleRequest={operation:"package_lifecycle";action:LifecycleAction;preview:boolean;revision:string;catalog_fingerprint:string;strategy_type:string;package_fingerprint:string;instance_id?:string;instance_fingerprint?:string;preview_fingerprint?:string};
type LifecyclePreview={action:LifecycleAction;affected_instances:{instance_id:string;state:string}[];journal_references:Record<string,number>;drain_status:string;blockers:string[];can_apply:boolean;preview_fingerprint:string};
export function PackageCatalog({catalog,owner,revision,disabled,onUpdate}:{catalog?:StrategyPackageCatalog;owner:boolean;revision?:string;disabled?:boolean;onUpdate:(data:State)=>void}){
 const [newId,setNewId]=useState<Record<string,string>>({}),[pending,setPending]=useState<{request:LifecycleRequest;plan:LifecyclePreview}|null>(null);
 const [busy,setBusy]=useState(false),[message,setMessage]=useState("");
 const busyRef=useRef(false);
 if(!catalog||catalog.state==="UNAVAILABLE")return null;
 const groups=groupPackageCatalog(catalog.packages);
 const locked=!!disabled||busy||!owner||!revision||!catalog.fingerprint;
 const request=async(body:LifecycleRequest)=>{
  const response=await fetch("/api/owner/instance-config",{method:"POST",credentials:"same-origin",
   headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
   body:JSON.stringify(body),signal:AbortSignal.timeout(35000)});
  const data=await response.json();
  if(!response.ok||!data.ok)throw Error(data.error||"PACKAGE CHANGE UNCONFIRMED");
  return data.result;
 };
 const preview=async(action:LifecycleAction,p:PackageRow,instance?:LifecycleInstance)=>{
  if(locked||busyRef.current||!revision||!catalog.fingerprint)return;
  const body:LifecycleRequest={operation:"package_lifecycle",action,preview:true,revision,
   catalog_fingerprint:catalog.fingerprint,strategy_type:p.strategy_id,package_fingerprint:p.package_fingerprint};
  if(action==="add"){body.instance_id=(newId[p.package_fingerprint]||"").trim();body.instance_fingerprint="NEW"}
  else if(instance){body.instance_id=instance.instance_id;body.instance_fingerprint=instance.instance_fingerprint}
  busyRef.current=true;setBusy(true);setPending(null);setMessage("");
  try{const plan:LifecyclePreview=await request(body);setPending({request:body,plan})}
  catch(e){setMessage(e instanceof Error?e.message:"PREVIEW UNAVAILABLE")}
  finally{busyRef.current=false;setBusy(false)}
 };
 const apply=async()=>{
  if(locked||busyRef.current||!pending?.plan.can_apply||pending.request.revision!==revision)return;
  busyRef.current=true;setBusy(true);setMessage("");
  try{
   const data=await request({...pending.request,preview:false,preview_fingerprint:pending.plan.preview_fingerprint});
   onUpdate(data);setPending(null);
   setMessage(data.lifecycle_result==="APPLIED"?"APPLIED · WORKER ACK":"SAVED · PENDING WORKER ACK");
  }catch(e){setMessage(e instanceof Error?e.message:"CHANGE UNCONFIRMED · REFRESH STATE");setPending(null)}
  finally{busyRef.current=false;setBusy(false)}
 };
 return <section className="lc-strategy-group" aria-label="Strategy package catalog">
  <strong className="lc-strategy-group-title">STRATEGY PACKAGES · {catalog.packages.length+" · VERIFIED PINS"}</strong>
  {catalog.packages.length===0?<p className="lc-certification-scope-note">No reviewed packages registered.</p>:
   groups.map(group=><section key={group.label} aria-label={group.label}>
    <h3 className="lc-strategy-group-title">{group.label}</h3>
    {group.items.map(p=>
     <div key={p.package_fingerprint} className="lc-strategy-detail">
      <strong>{p.strategy_id} · v{p.version}</strong>
      <p>{p.state} · PIN VERIFIED · {p.configured_instances.length} active · {p.worker_applied?"APPLIED":!(p.instances?.length)&&p.state!=="RETIRED"?"NO INSTANCE":"NOT APPLIED"}</p>
      <p className="lc-certification-scope-note">Reviewed pin fingerprint · {p.package_fingerprint.slice(0,12)}</p>
      {(p.instances||[]).map(i=><div key={i.instance_id}>
       <span>{i.instance_id} · {i.state}</span>
       {owner&&i.state==="ACTIVE"&&<button type="button" disabled={locked} onClick={()=>void preview("pause",p,i)}>Pause</button>}
       {owner&&i.state==="PAUSED"&&<button type="button" disabled={locked} onClick={()=>void preview("resume",p,i)}>Resume</button>}
       {owner&&(i.state==="ACTIVE"||i.state==="PAUSED")&&<button type="button" disabled={locked} onClick={()=>void preview("remove",p,i)}>Remove</button>}
      </div>)}
      {owner&&<div>
       {p.state!=="RETIRED"&&<>
        <input aria-label={"New instance ID for "+p.strategy_id} maxLength={64} value={newId[p.package_fingerprint]||""}
          onChange={e=>setNewId(old=>({...old,[p.package_fingerprint]:e.target.value}))} disabled={locked}/>
        <button type="button" disabled={locked||!/^[A-Za-z][A-Za-z0-9_-]{1,63}$/.test((newId[p.package_fingerprint]||"").trim())} onClick={()=>void preview("add",p)}>Add SHADOW</button>
        <button type="button" disabled={locked} onClick={()=>void preview("retire",p)}>Retire</button>
       </>}
       <button type="button" disabled={locked} onClick={()=>void preview("upgrade",p)}>Upgrade preview</button>
       {p.state==="RETIRED"&&<button type="button" disabled={locked} onClick={()=>void preview("uninstall",p)}>Uninstall preview</button>}
      </div>}
     </div>)}
   </section>)}
  {pending&&owner&&<div className="lc-strategy-detail" role="region" aria-label="Confirm package lifecycle">
   <strong>{pending.plan.action.toUpperCase()} · {pending.request.strategy_type}</strong>
   <p>{pending.plan.affected_instances.map(i=>i.instance_id+" ("+i.state+")").join(", ")||"No configured instances"}</p>
   <p>Journal references (not live drain proof): {Object.entries(pending.plan.journal_references).map(([k,n])=>k+"="+n).join(" · ")}</p>
   <p>Drain: {pending.plan.drain_status}. No broker orders or package files changed.</p>
   {pending.plan.blockers.length>0&&<p role="status">{pending.plan.blockers.join(" · ")}</p>}
   {pending.request.revision!==revision&&<p role="alert">STALE PREVIEW · PREVIEW AGAIN</p>}
   <button type="button" disabled={locked||!pending.plan.can_apply||pending.request.revision!==revision} onClick={()=>void apply()}>Confirm {pending.plan.action}</button>
   <button type="button" disabled={busy} onClick={()=>setPending(null)}>Cancel</button>
  </div>}
  {message&&<p role="status">{message}</p>}
 </section>;
}

function PortfolioComplianceBanner({pollMs}:{pollMs:number}){
 const [compliance,setCompliance]=useState<PortfolioComplianceResponse|null>(null);
 useEffect(()=>{
  let disposed=false;
  const loadCompliance=async()=>{
   try{
    const response=await fetch("/api/portfolio-compliance",{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(4000)});
    if(!response.ok)return;
    const data:PortfolioComplianceResponse=await response.json();
    if(!disposed&&data?.portfolio)setCompliance(data);
   }catch{if(!disposed)setCompliance(null)}
  };
  void loadCompliance();
  const timer=setInterval(loadCompliance,Math.max(5000,pollMs));
  return()=>{disposed=true;clearInterval(timer)};
 },[pollMs]);
 if(!compliance)return null;
 return <div className="lc-portfolio-compliance" role="region" aria-label="Portfolio and Fund Compliance">
  {compliance.portfolio.label==="UNAVAILABLE"
   ? <span>PORTFOLIO UNAVAILABLE · {compliance.portfolio.reason}</span>
   : <><span>PORTFOLIO ({compliance.portfolio.label}) · USED {compliance.portfolio.account_budget_used.toFixed(2)} / {compliance.portfolio.account_budget_total.toFixed(2)}</span>
     {" · "}<span>EXTERNAL: {compliance.portfolio.external_position_count} ({compliance.portfolio.external_exposure_risk.toFixed(2)})</span></>}
  {compliance.hwm&&<><span>{" · "}HWM: {compliance.hwm.status}{compliance.hwm.status==="VERIFIED_SINCE_CHECKPOINT"&&compliance.hwm.updated_at_utc?" ("+compliance.hwm.updated_at_utc+")":compliance.hwm.reason?" ("+compliance.hwm.reason+")":""}</span></>}
 </div>;
}

// Owner decision 2026-12-03: the LIVE portfolio/fund/HWM banner stays hidden in
// the Command Center. The backend endpoint and its evidence stay available.
const SHOW_PORTFOLIO_BANNER = false;

export function StrategyControls({owner,pollMs,config,readiness}:{owner:boolean;pollMs:number;config:UIConfig;readiness?:ExecutionReadinessPayload|null}){
 const [expanded,setExpanded]=useState<Set<string>>(new Set()),[ranking,setRanking]=useState<Ranking|null>(null),[rankError,setRankError]=useState("");
 const [ackLate,setAckLate]=useState(false);
 useEffect(()=>{
  let disposed=false,timer:ReturnType<typeof setTimeout>,generation=0;
  const poll=async()=>{
   const requestGeneration=++generation;
   try{
    const response=await fetch("/api/strategy-ranking",{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
    if(!response.ok)throw Error();
    const data:Ranking=await response.json();
    if(data.source!=="forex_ai_strategy_ranking"||!Array.isArray(data.strategies))throw Error();
    if(!disposed&&requestGeneration===generation){setRanking(data);setRankError("")}
   }catch{if(!disposed&&requestGeneration===generation)setRankError("RANKING UNAVAILABLE")}
   if(!disposed&&requestGeneration===generation)timer=setTimeout(()=>void poll(),pollMs);
  };
  const reset=()=>{clearTimeout(timer);setRanking(null);void poll()};
  const storage=(event:StorageEvent)=>{if(event.key==="forex-ai-session-reset")reset()};
  window.addEventListener("session-reset",reset);
  window.addEventListener("storage",storage);
  void poll();return()=>{disposed=true;generation++;clearTimeout(timer);window.removeEventListener("session-reset",reset);window.removeEventListener("storage",storage)};
 },[pollMs]);
 const [state,setState]=useState<State|null>(null),[error,setError]=useState(""),[errorStrategyId,setErrorStrategyId]=useState<string|null>(null);
 const [pending,setPending]=useState<{id:string;mode:string;revision?:string}|null>(null);
 const pendingRef=useRef(pending);pendingRef.current=pending;
 const latestObserved=useRef(0),refreshing=useRef(false);
 const acceptState=useCallback((data:State)=>{
  if(!shouldAcceptPolledState(data,latestObserved.current))return false;
  const at=Date.parse(data.observed_at);
  latestObserved.current=at;setState(data);return true;
 },[]);
 const refresh=useCallback(async()=>{
  if(refreshing.current)return;refreshing.current=true;
  try{
  const response=await fetch("/api/strategies",{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
  if(!response.ok)throw Error("STRATEGY STATE UNAVAILABLE");
  const data=await response.json();
  if(data.source!=="active_strategy_config"||typeof data.revision!=="string"||!Array.isArray(data.strategies))throw Error("INVALID STRATEGY STATE");
  if(!acceptState(data))return;
  const request=pendingRef.current;
  if(request&&data.applied&&(!request.revision||data.revision===request.revision)&&data.strategies.some((s:Strategy)=>s.id===request.id&&s.desired_mode===request.mode)){
   setPending(null);pendingRef.current=null;
  }
  }finally{refreshing.current=false}
 },[acceptState]);
 useEffect(()=>{
  let disposed=false;
  const poll=()=>void refresh().then(()=>{if(!disposed){setError("");setErrorStrategyId(null)}}).catch(()=>{if(!disposed){setError("STATE UNAVAILABLE · CONTROLS PAUSED");setErrorStrategyId("")}});
  poll();const timer=setInterval(poll,pending?config.layout.ackPollMs:pollMs);return()=>{disposed=true;clearInterval(timer)};
 },[refresh,pollMs,!!pending,config.layout.ackPollMs]);
 useEffect(()=>{setAckLate(false);if(!pending)return;const timer=setTimeout(()=>setAckLate(true),config.layout.ackWarningMs);return()=>clearTimeout(timer)},[pending?.id,config.layout.ackWarningMs]);
 const toggle=async(strategy:Strategy)=>{
  if(!owner||!state||(pending?.id===strategy.id))return;
  const currentOn=(strategy.saved_mode??strategy.desired_mode)==="trade"&&!strategy.certificate_block_reason;
  if(!currentOn&&strategy.trade_allowed===false)return;
  if(!currentOn&&deriveInstanceTruth(strategy,state,readiness,pending).scopeBlockReason)return;
   const mode=currentOn?"shadow":"trade";
  const request={id:strategy.id,mode};setPending(request);pendingRef.current=request;setError("");setErrorStrategyId(null);
  try{
   const response=await fetch("/api/strategy-mode",{method:"POST",credentials:"same-origin",
    headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({strategy_id:strategy.id,run_mode:mode,revision:state.revision,instance_fingerprint:strategy.parameters_fingerprint,verify_ack:true}),
    signal:AbortSignal.timeout(35000)});
   const result=await response.json();
   if(!response.ok||!result.ok)throw Error(result.error||"CHANGE REJECTED");
   const acknowledgedRequest={...request,revision:result.result.revision};
   pendingRef.current=acknowledgedRequest;setPending(acknowledgedRequest);
   acceptState(result.result);
   if(result.result.applied){setPending(null);pendingRef.current=null}
   await refresh();
  }catch(e){
   setError(e instanceof Error?e.message:"CHANGE UNCONFIRMED");
   setErrorStrategyId(strategy.id);
   // Re-read authority after a lost response; never invent an ON/OFF rollback.
   try{await refresh()}catch{setError(previous=>(previous??"CHANGE UNCONFIRMED")+" · READBACK UNAVAILABLE")}
   setPending(null);pendingRef.current=null;
  }
 };
 const sortedStrategies=(state?.strategies ?? []).sort((a,b)=>{
  const ra=ranking?.strategies.find(x=>x.strategy_id===(a.strategy_type||a.id))?.rank??Infinity;
  const rb=ranking?.strategies.find(x=>x.strategy_id===(b.strategy_type||b.id))?.rank??Infinity;
  return ra===rb?0:ra-rb;
 });
 // Grouping is derived from each instance's own package scope (instrument · TF);
 // there is no built-in strategy-id group table.
 const groups:{id:string;title:string;entries:typeof sortedStrategies}[]=[];
 for(const strategy of sortedStrategies){
  const scope=strategyScope(strategy.strategy_type||strategy.id, configuredSymbols(strategy.symbols), strategy.decision_timeframe||null);
  const existing=groups.find(group=>group.id===scope.id);
  if(existing)existing.entries.push(strategy);
  else groups.push({id:scope.id,title:scope.title,entries:[strategy]});
 }
  return <section className="lc-panel lc-strategies" aria-label="Trading strategies">
   <div className="lc-panel-title"><span>TRADING STRATEGIES</span><span>{state?sortedStrategies.length:"—"}</span></div>
  <div className="lc-strategy-list">{groups.map(group=>{
   const entries=group.entries;
   return entries.length>0?<section key={group.id} className="lc-strategy-group" aria-label={group.title}>
    <h3 className="lc-strategy-group-title">{group.title}</h3>
    {entries.map(s=>{
   const rankAvailable=ranking?.status!=="ACCOUNT_IDENTITY_UNAVAILABLE";
   const rank=rankAvailable?ranking?.strategies.find(x=>x.strategy_id===(s.strategy_type||s.id)):undefined,open=expanded.has(s.id);
   const truth=deriveInstanceTruth(s,state!,readiness,pending);
   const scopedSymbols=configuredSymbols(s.symbols);
   const strategyName=strategyDisplayName(s.strategy_type||s.id,scopedSymbols,s.decision_timeframe||null);
   const instanceStats=rankAvailable?ranking?.instances?.find(x=>x.instance_id===s.id):undefined;
    const hours=typeof ranking?.window_seconds==="number"?ranking.window_seconds/3600:null;
    const lifetimeScope=ranking?.history_scope==="ALL_RETAINED";
    const scopeBase=lifetimeScope?"ALL":ranking?.history_scope==="SESSION"?(ranking?.session_started_at?"SESSION":"ALL"):(hours!=null?`${Number.isInteger(hours)?hours:Math.round(hours)}h`:"SESSION");
    const scopeSuffix=!lifetimeScope&&ranking?.session_started_at&&ranking?.history_scope!=="SESSION"?" ∩ session":"";
    const emptyRankLabel=rank?(rank.excluded>0?`CLOSED UNVALUED (${rank.excluded} excluded)`:"NO CLOSED OUTCOMES"):"RANKING UNAVAILABLE";
    const pnlText=rank?.net_pnl!=null?`VIRTUAL PnL ${rank.net_pnl>=0?"+":"-"}${Math.abs(rank.net_pnl).toFixed(2)} ${ranking?.currency??"N/A"} (${scopeBase}${scopeSuffix})`:emptyRankLabel;
    const entriesText=rank?.shadow_signals!=null?`${rank.shadow_signals} shadow entries`:rank?.shadow_orders!=null?`${rank.shadow_orders} simulated entries`:"ENTRIES UNAVAILABLE";
    const wrLabel=lifetimeScope?"LIFETIME WR ":(ranking?.session_started_at?"SESSION WR ":"LIFETIME WR ");
   const on=truth.savedMode==="trade"&&!truth.certificateBlockReason,waiting=truth.pendingAck;
   return <article key={s.id} data-strategy-id={s.id} data-readiness={truth.readinessState} className={"lc-strategy-card"+(truth.ackConfirmed&&truth.savedMode==="trade"&&truth.effectiveMode==="trade"?" is-on":"")+(waiting?" is-pending":"")+(rank?.rank===1&&!rankError?" is-champion":"")} style={{"--rank-glow":config.effects.enableGlow?config.effects.rankingGlowIntensity:0} as React.CSSProperties}>
    <span className="sr-only">{["MODE", "saved=" + truth.savedMode, "applied=" + truth.appliedMode, "effective=" + truth.effectiveMode].join(" · ")}</span>
    <div className="lc-strategy-card-top"><button type="button" className="lc-strategy-name" aria-expanded={open} aria-controls={"strategy-detail-"+s.id} onClick={()=>setExpanded(previous=>{const next=new Set(previous);if(next.has(s.id)){next.delete(s.id)}else{next.add(s.id)}return next})}>{rank?.rank!=null&&<span className="lc-rank-badge" aria-label={"Rank "+rank.rank}>#{rank.rank}</span>}<span className="lc-strategy-title-text">{strategyName}<small className="lc-strategy-winrate" style={{whiteSpace:"normal",overflowWrap:"anywhere"}}>{"SCOPE: "+(scopedSymbols.join("/")||"NOT ASSIGNED")+" · "+truth.decisionTimeframe}<br/>{ranking?.aggregation_scope==="STRATEGY_TYPE"?"TYPE AGGREGATE · ":""}SIMULATION · {pnlText} · {wrLabel}{rank?.shadow_wr!=null?rank.shadow_wr.toFixed(1)+"%":"N/A"} · {entriesText}{rank?.rank==null?" · UNRANKED":""}</small></span></button>
     <div className="lc-strategy-actions">
      {truth.scopeBlockReason&&<span className="lc-strategy-ack" role="status">{truth.scopeBlockReason}</span>}
      {truth.certificateBlockReason&&<span className="lc-strategy-ack" role="status">{truth.certificateBlockReason}</span>}
       {s.trade_allowed===false&&!truth.scopeBlockReason&&!truth.certificateBlockReason&&<span className="lc-strategy-ack">{s.package_state==="VERIFIED_PIN"?"PACKAGE · PIN VERIFIED":"SHADOW ONLY"}</span>}
      {waiting&&<span className="lc-strategy-ack" role="status" aria-label={formatAckStatusLabel(truth,ackLate)}>{ackLate?"ACK DELAYED":"PENDING ACK"}</span>}
      <button type="button" role="switch" aria-label={"Trade "+(TITLES[s.id]||s.id)} aria-checked={on}
       disabled={s.trade_allowed===false||!owner||(pending?.id===s.id)||(errorStrategyId===s.id)||(errorStrategyId===""&&!!error)||(!on&&(state?.compatible===false||Boolean(truth.scopeBlockReason)))}
       className="lc-strategy-switch" onClick={()=>void toggle(s)}><span/></button>
     </div></div>
    {open&&<div className="lc-strategy-detail" id={"strategy-detail-"+s.id}>
     <p>{strategyName} · MODE: {truth.effectiveMode}</p>
     {s.certificate&&<p>CERTIFICATE · {s.certificate.status}{s.certificate.certificate_id?" · "+s.certificate.certificate_id:""}{s.certificate.expires_at_utc?" · EXPIRES "+s.certificate.expires_at_utc:""}</p>}
     <p>INSTANCE PnL: {instanceStats?(instanceStats.net_pnl!=null&&ranking?.currency?instanceStats.net_pnl.toFixed(2)+" "+ranking.currency:"NO CLOSED OUTCOMES"):"UNAVAILABLE"}
      {" · WR: "}{instanceStats?.shadow_wr!=null?instanceStats.shadow_wr.toFixed(1)+"%":"N/A"}
      {" · Entries: "}{instanceStats?(instanceStats.shadow_signals??instanceStats.shadow_orders??"N/A"):"UNAVAILABLE"}{instanceStats&&" (simulated)"}</p>
     {owner&&<OperatingProfileEditor strategy={s} state={state!} owner={owner} onSaved={refresh}/>}
     <div className="lc-strategy-profile-block">
      <p>PROFILE · {(s.capital_profile?.taxonomy||"original").toUpperCase()} · {s.capital_profile?.status||"UNAVAILABLE"}{s.capital_profile?.sizing_mode?" · SIZING: "+s.capital_profile.sizing_mode.toUpperCase():""}{s.capital_profile?.risk_per_trade_pct!=null?" · RISK: "+s.capital_profile.risk_per_trade_pct+"%":""}</p>
      {s.capital_profile?.status==="UNAVAILABLE"&&<p>{s.capital_profile.reason||"ACCOUNT EVIDENCE UNAVAILABLE"}{s.capital_profile.operating_profile?.risk_per_trade_pct!=null?" · SAVED RISK: "+s.capital_profile.operating_profile.risk_per_trade_pct+"%":""}</p>}
      {s.parameters&&typeof s.parameters==="object"&&<>
       {s.editable_financial_keys&&s.editable_financial_keys.length>0&&<p className="lc-editable-keys">FINANCIAL INPUTS · {s.editable_financial_keys.join(", ")}</p>}
       {s.locked_alpha_keys&&s.locked_alpha_keys.length>0&&<p className="lc-locked-keys">LOCKED ALPHA · {s.locked_alpha_keys.length} parameters immutable</p>}
      </>}
     </div>
     {scopedSymbols.length===1&&<div className="lc-certification-block">
      <strong>CERTIFICATION · {scopedSymbols[0]}</strong>
      {s.certificate?<>
       <div>STATUS · {s.certificate.status}</div>
       {s.certificate.certificate_id&&<div>ID · {s.certificate.certificate_id}</div>}
       {s.certificate.issued_at_utc&&<div>ISSUED · {s.certificate.issued_at_utc}</div>}
       {s.certificate.expires_at_utc&&<div>EXPIRES · {s.certificate.expires_at_utc}</div>}
       <div className="lc-certification-scope-note">Research PF/profit/drawdown/Sharpe metrics are not supplied by this certificate and are not implied.</div>
      </>:<div>STATUS · NOT PROVIDED</div>}
     </div>}
     {scopedSymbols.length!==1&&<p className="lc-certification-scope-note">CERTIFICATION · Chỉ hiển thị khi instance khai báo đúng một cặp tiền.</p>}
    </div>}
   </article>;
  })}</section>:null;
  })}</div>
  {SHOW_PORTFOLIO_BANNER&&<PortfolioComplianceBanner pollMs={pollMs}/>}
  {rankError&&<p className="lc-control-error" role="alert">{rankError}</p>}
  {error&&<p className="lc-control-error" role="alert">{error}</p>}
 </section>;
}
