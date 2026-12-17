import {useDialogFocus} from "./dialog-focus";
import {deriveInstanceTruth,formatAckStatusLabel,shouldAcceptPolledState,groupPackageCatalog} from "./instance-truth";
import {configuredSymbols, strategyScope, strategyDisplayName, TITLES} from "./strategy-presentation";
export {TITLES} from "./strategy-presentation";
import {releaseHeaders} from "./release";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {ownerErrorCode,ownerMessage} from "./owner-messages";
import {OperatingProfileEditor} from "./OperatingProfileEditor";
import {useCallback,useEffect,useRef,useState} from "react";
import type {ExecutionReadinessPayload,PortfolioComplianceResponse,StrategyControlItem,StrategyControlsState as State,StrategyPackageCatalog} from "./types";
import type {UIConfig} from "./ui-config";
type Strategy=StrategyControlItem & {latest_candidate_risk?:null|{at:string;symbol:string;risk_approved:boolean|null;risk_reasons:string[];result:"RISK_APPROVED"|"RISK_BLOCKED"|"RISK_NOT_EVALUATED"}};
type Rank={strategy_id:string;instance_id?:string;rank:number|null;net_pnl:number|null;closed:number;wins:number;losses:number;pending:number;excluded:number;shadow_net_unavailable?:number;shadow_orders?:number;shadow_wr?:number|null;shadow_closed?:number;shadow_signals?:number;shadow_tp?:number;shadow_sl?:number;shadow_be?:number;shadow_time?:number;shadow_gap?:number;shadow_expired?:number;shadow_pin_changed?:number};
type Ranking={aggregation_scope?:string;source:string;as_of:string;next_update_at:string;currency:string|null;status:string;window_seconds:number;history_scope?:string;effective_start_at?:string|null;session_started_at?:string|null;strategies:Rank[];instances?:Rank[]};
type LifecycleAction="add"|"pause"|"resume"|"remove"|"retire"|"upgrade"|"uninstall";
type PackageRow=StrategyPackageCatalog["packages"][number];
type LifecycleInstance=NonNullable<PackageRow["instances"]>[number];
type LifecycleRequest={operation:"package_lifecycle";action:LifecycleAction;preview:boolean;revision:string;catalog_fingerprint:string;strategy_type:string;package_fingerprint:string;instance_id?:string;instance_fingerprint?:string;preview_fingerprint?:string};
type LifecyclePreview={action:LifecycleAction;affected_instances:{instance_id:string;state:string}[];journal_references:Record<string,number>;drain_status:string;blockers:string[];can_apply:boolean;preview_fingerprint:string};
type StrategyError={cause:unknown;fallback:string};
const INSTANCE_STATES=new Map([
 ["ACTIVE","Đang hoạt động"],["PAUSED","Đã tạm dừng"],["DRAINING","Đang chờ xử lý hết lệnh"],
 ["RETIRED","Đã ngừng sử dụng"],["NEW","Mới"],["CONFIGURED","Đã cấu hình"],["REGISTERED","Đã đăng ký"],
]);
const DRAIN_STATES=new Map([
 ["DRAINED","Đã xác minh không còn lệnh hoặc vị thế liên quan"],
 ["ACTIVE_EXPOSURE","Vẫn còn lệnh, vị thế hoặc trạng thái cần xử lý"],
 ["UNVERIFIED","Chưa xác minh được trạng thái lệnh và vị thế"],
]);
const PACKAGE_BLOCKERS=new Map([
 ["POSITIVE_BROKER_DRAIN_UNVERIFIED","Chưa xác minh với broker rằng không còn vị thế và lệnh chờ."],
 ["SEALED_RELEASE_CHANGE_REQUIRED","Cần bản phát hành mới đã xác minh để thay đổi gói."],
 ["DEPENDENCY_AND_PROTECTIVE_HANDLER_ACCEPTANCE_REQUIRED","Cần xác minh thành phần phụ thuộc và bộ xử lý bảo vệ lệnh."],
 ["PACKAGE_NOT_RETIRED","Cần ngừng sử dụng gói trước khi gỡ."],
]);
const SCOPE_BLOCKERS=new Map([
 ["SYMBOL_SCOPE_UNASSIGNED","Chưa gán mã giao dịch cho chiến lược."],
 ["SYMBOL_SCOPE_MULTIPLE","Chiến lược phải được gán đúng một mã giao dịch."],
 ["DECISION_TIMEFRAME_UNASSIGNED","Chưa gán khung thời gian ra quyết định hợp lệ."],
]);
const CERTIFICATE_BLOCKERS=new Map([
 ["PACKAGE_PIN_REQUIRED","Cần phiên bản gói đã xác minh để bật giao dịch."],
 ["CERTIFICATE_MISSING","Chưa có chứng nhận giao dịch cho chiến lược."],
 ["CERTIFICATE_CATALOG_INVALID","Danh mục chứng nhận không hợp lệ."],
 ["CERTIFICATE_BINDING_MISMATCH","Chứng nhận không khớp chiến lược hoặc phạm vi đã cấu hình."],
 ["CERTIFICATE_NOT_YET_VALID","Chứng nhận chưa đến thời điểm có hiệu lực."],
 ["CERTIFICATE_EXPIRED","Chứng nhận đã hết hạn."],
 ["CERTIFICATE_REVOKED","Chứng nhận đã bị thu hồi."],
 ["CERTIFICATE_REAUTHORIZATION_REQUIRED","Cần xác nhận lại quyền giao dịch cho chiến lược."],
 ["CERTIFICATE_AUTHORITY_UNAVAILABLE","Không xác minh được với nguồn cấp chứng nhận."],
 ["CERTIFICATE_CANDIDATE_PREAUTHORIZATION","Chiến lược mới được chấp thuận sơ bộ, chưa có quyền giao dịch."],
]);
const CERTIFICATE_STATES=new Map([
 ["VALID","Đang có hiệu lực"],["BUILT_IN_EXEMPT","Chiến lược tích hợp được miễn chứng nhận"],
 ["PINNED_PACKAGE","Gói đã xác minh phiên bản"],
]);
const PROFILE_STATES=new Map([
 ["FINANCIAL_ACKNOWLEDGED","Đã xác nhận cấu hình tài chính"],
 ["CONFIG_ACKNOWLEDGED","Đã xác nhận cấu hình; chưa xác nhận tài chính"],
 ["SAVED_PREVIEW","Đã lưu; chưa xác nhận áp dụng"],["UNAVAILABLE","Chưa xác minh được hồ sơ"],
]);
function StrategyBlocker({reason,fallback}:{reason:string;fallback:string}){
 const code=ownerErrorCode(reason),text=ownerMessage(reason,fallback);
 return <details className="lc-strategy-ack" style={{maxWidth:"12em",whiteSpace:"normal",overflowWrap:"anywhere"}}>
  <summary>{text}</summary>
  {code&&<code>{code}</code>}
 </details>;
}
export function PackageCatalog({catalog,owner,revision,disabled,onUpdate}:{catalog?:StrategyPackageCatalog;owner:boolean;revision?:string;disabled?:boolean;onUpdate:(data:State)=>void}){
 const [newId,setNewId]=useState<Record<string,string>>({}),[pending,setPending]=useState<{request:LifecycleRequest;plan:LifecyclePreview}|null>(null);
 const [busy,setBusy]=useState(false),[message,setMessage]=useState("");
 const [error,setError]=useState<StrategyError|null>(null);
 const busyRef=useRef(false);
 if(!catalog||catalog.state==="UNAVAILABLE")return null;
 const groups=groupPackageCatalog(catalog.packages);
 const locked=!!disabled||busy||!owner||!revision||!catalog.fingerprint;
 const request=async(body:LifecycleRequest)=>{
  const response=await fetch("/api/owner/instance-config",{method:"POST",credentials:"same-origin",
   headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
   body:JSON.stringify(body),signal:AbortSignal.timeout(35000)});
  if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
  const data=await response.json();
  if(!data?.ok)throw operatorRequestError(data,response.status);
  return data.result;
 };
 const preview=async(action:LifecycleAction,p:PackageRow,instance?:LifecycleInstance)=>{
  if(locked||busyRef.current||!revision||!catalog.fingerprint)return;
  const body:LifecycleRequest={operation:"package_lifecycle",action,preview:true,revision,
   catalog_fingerprint:catalog.fingerprint,strategy_type:p.strategy_id,package_fingerprint:p.package_fingerprint};
  if(action==="add"){body.instance_id=(newId[p.package_fingerprint]||"").trim();body.instance_fingerprint="NEW"}
  else if(instance){body.instance_id=instance.instance_id;body.instance_fingerprint=instance.instance_fingerprint}
  busyRef.current=true;setBusy(true);setPending(null);setMessage("");setError(null);
  try{const plan:LifecyclePreview=await request(body);setPending({request:body,plan})}
  catch(cause){setError({cause,fallback:"Không tải được bản xem trước thay đổi gói."});}
  finally{busyRef.current=false;setBusy(false)}
 };
 const apply=async()=>{
  if(locked||busyRef.current||!pending?.plan.can_apply||pending.request.revision!==revision)return;
  busyRef.current=true;setBusy(true);setMessage("");setError(null);
  try{
   const data=await request({...pending.request,preview:false,preview_fingerprint:pending.plan.preview_fingerprint});
   onUpdate(data);setPending(null);
   setMessage(data.lifecycle_result==="APPLIED"?"Đã lưu · tiến trình giao dịch đã xác nhận áp dụng.":"Đã lưu · đang chờ tiến trình giao dịch xác nhận.");
   }catch(cause){setError({cause,fallback:"Chưa xác minh được thay đổi gói. Tải lại trạng thái trước khi thử lại."});setPending(null);}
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
       <p>{INSTANCE_STATES.get(p.state)??"Chưa xác định trạng thái gói"} · Đã xác minh phiên bản · {p.configured_instances.length} đang hoạt động · {p.worker_applied?"Đã áp dụng":!(p.instances?.length)&&p.state!=="RETIRED"?"Chưa có phiên bản chiến lược":"Chưa xác nhận áp dụng"}</p>
      <p className="lc-certification-scope-note">Reviewed pin fingerprint · {p.package_fingerprint.slice(0,12)}</p>
      {(p.instances||[]).map(i=><div key={i.instance_id}>
        <span>{i.instance_id} · {INSTANCE_STATES.get(i.state)??"Chưa xác định"}</span>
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
    <p>{pending.plan.affected_instances.map(i=>i.instance_id+" ("+(INSTANCE_STATES.get(i.state)??"Chưa xác định")+")").join(", ")||"Chưa có phiên bản chiến lược được cấu hình"}</p>
   <p>Journal references (not live drain proof): {Object.entries(pending.plan.journal_references).map(([k,n])=>k+"="+n).join(" · ")}</p>
    <p>{DRAIN_STATES.get(pending.plan.drain_status)??"Chưa xác định trạng thái lệnh và vị thế"}. Bản xem trước không thay đổi lệnh broker hay tệp của gói.</p>
    {pending.plan.blockers.map((code,index)=><OwnerErrorNotice key={index} error={code}
     fallback={PACKAGE_BLOCKERS.get(code)??"Chưa đủ điều kiện để thay đổi gói."}/>)}
    {pending.request.revision!==revision&&<p role="alert">Cấu hình đã thay đổi. Vui lòng tạo lại bản xem trước.</p>}
   <button type="button" disabled={locked||!pending.plan.can_apply||pending.request.revision!==revision} onClick={()=>void apply()}>Confirm {pending.plan.action}</button>
   <button type="button" disabled={busy} onClick={()=>setPending(null)}>Cancel</button>
  </div>}
   {message&&<p role="status">{message}</p>}
   {error&&<OwnerErrorNotice error={error.cause} fallback={error.fallback}/>}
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

type StewardAck={state:string;acknowledged:boolean;applied:boolean;revision:string|null;requested_revision?:string|null;mode:string|null;internal_mode?:string|null;at_utc:string|null;matches_revision:boolean};
type StewardHistoryItem={at_utc:string;symbol?:string|null;strategy_id:string;regime:string;session:string;evidence_count:number;evidence_origin:{real:number;shadow:number;sufficient_for_ranking:boolean};recommendation:string;reason:string;priority_delta:number;shadow_first:boolean;admission_change:string;applied:boolean};
type StewardHistory={read_only:boolean;page:number;page_size:number;total:number;pages:number;items:StewardHistoryItem[];truncated:boolean};
type StewardProjection={source:string;observed_at?:string;config_state:string;revision:string;requested_mode:string;applied_mode:string;scanner_ack:StewardAck;effective_mode:string;effective_label?:string;effective_reason?:string|null;advisory:{state:string;generated_at_utc:string|null;expires_at_utc:string|null;snapshot_mode:string|null;snapshot_reason?:string|null;config_revision?:string|null;expired:boolean;fenced:boolean};scope:{ranking_and_shadow_demotion_only:boolean;intervenes_positions:boolean;intervenes_risk:boolean};evidence:{state:string;label?:string;reason:string;ranking_activation_from_fixture_allowed:boolean;source_breakdown?:{real_outcomes:number;shadow_outcomes:number;advisory_buckets:number;sources_separated?:boolean}};history:StewardHistory};
type StewardPreview={preview:true;can_apply:boolean;blockers?:string[];current_revision:string;requested_mode:string;mode:string;internal_mode:string;preview_fingerprint:string;warnings:string[];fail_safe_default:string};
export type StewardPanelProps={owner:boolean;pollMs:number};
const STEWARD_CONFIG_STATES:Record<string,string>={
 DEFAULT:"DEFAULT · no saved config",
 VALID:"SAVED CONFIG",
 INVALID:"INVALID CONFIG",
};
const STEWARD_ACK_STATES:Record<string,string>={
 NO_CONFIG:"Not applicable · no saved configuration",
 PENDING:"PENDING · awaiting scanner acknowledgement",
 ACKNOWLEDGED:"ACKNOWLEDGED",
 INVALID_CONFIG:"INVALID_CONFIG · not acknowledged",
};
export function StewardPanel({owner,pollMs}:StewardPanelProps){
 const [projection,setProjection]=useState<StewardProjection|null>(null);
 const [unavailable,setUnavailable]=useState(false);
 const edited=useRef(false);
 const [page,setPage]=useState(1);
 const [historyOpen,setHistoryOpen]=useState(false);
 const historyVisible=Boolean(owner&&projection&&historyOpen);
 const historyDialog=useDialogFocus<HTMLDialogElement>({open:historyVisible,onClose:()=>setHistoryOpen(false)});
 const historyOpener=useRef<HTMLButtonElement>(null);
 useEffect(()=>{
  const dialog=historyDialog.current;
  if(!dialog)return;
  if(historyVisible&&!dialog.open){
   dialog.showModal();
   dialog.querySelector("button")?.focus();
  }else if(!historyVisible&&dialog.open){
   dialog.close();
  }
 },[historyDialog,historyVisible]);
 const [mode,setMode]=useState<"SHADOW"|"ACTIVE">("SHADOW");
 const [preview,setPreview]=useState<StewardPreview|null>(null);
 const [busy,setBusy]=useState(false);
 const [message,setMessage]=useState("");
 const [error,setError]=useState<StrategyError|null>(null);
 const refresh=useCallback(async(targetPage=page)=>{
  const response=await fetch(`/api/owner/steward-config?page=${targetPage}&page_size=10`,{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
  if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
  const data=await response.json();
  if(data?.source!=="forex_ai_steward_control"||typeof data?.revision!=="string")throw Error("INVALID_STEWARD_STATE");
  return data as StewardProjection;
 },[page]);
 useEffect(()=>{
  if(!owner||busy)return;
  let disposed=false;
  const load=async()=>{
   try{const data=await refresh(page);if(!disposed){
    if(!edited.current)setMode(data.requested_mode==="ACTIVE"?"ACTIVE":"SHADOW");
    setProjection(data);setUnavailable(false);
   }}
   catch{if(!disposed){setUnavailable(true);setPreview(null)}}
  };
  void load();
  const timer=setInterval(()=>void load(),Math.max(5000,pollMs));
  return()=>{disposed=true;clearInterval(timer)};
 },[owner,page,pollMs,refresh,busy]);
 const request=async(body:Record<string,unknown>)=>{
  const response=await fetch("/api/owner/instance-config",{method:"POST",credentials:"same-origin",
   headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
   body:JSON.stringify(body),signal:AbortSignal.timeout(40000)});
  if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
  const data=await response.json();
  if(!data?.ok)throw operatorRequestError(data,response.status);
  return data.result;
 };
 const startPreview=async()=>{
  if(!owner||!projection||busy)return;
  setBusy(true);setPreview(null);setMessage("");setError(null);
  try{
   const plan=await request({operation:"steward_config",preview:true,mode,revision:projection.revision});
   if(plan?.preview!==true||typeof plan?.preview_fingerprint!=="string")throw Error("INVALID_STEWARD_PREVIEW");
   setPreview(plan as StewardPreview);
  }catch(cause){setError({cause,fallback:"Could not create the Steward configuration preview."})}
  finally{setBusy(false)}
 };
 const apply=async()=>{
  if(!owner||!projection||!preview||busy||unavailable||!preview.can_apply||preview.mode!==mode||preview.current_revision!==projection.revision)return;
  setBusy(true);setMessage("");setError(null);
  try{
   const result=await request({operation:"steward_config",preview:false,mode,revision:projection.revision,preview_fingerprint:preview.preview_fingerprint});
   if(result?.source!=="forex_ai_steward_control")throw Error("INVALID_STEWARD_STATE");
   edited.current=false;setProjection(result as StewardProjection);setPreview(null);setPage(1);
   setMessage("Steward configuration saved; scanner ACK and effective mode are shown separately.");
  }catch(cause){setError({cause,fallback:"Could not verify the Steward configuration change."});setPreview(null)}
  finally{setBusy(false)}
 };
 if(!owner)return null;
 if(!projection)return <p role="status">{unavailable?"Steward status unavailable. Retrying…":"Loading Steward settings…"}</p>;
 const ack=projection.scanner_ack;
 const history=projection.history;
 const breakdown=projection.evidence.source_breakdown;
 const locked=busy||unavailable;
 return <section className="lc-steward-panel" aria-label="Steward control and history">
  <div className="lc-setup-section-title">STEWARD · {STEWARD_CONFIG_STATES[projection.config_state]??projection.config_state}</div>
  {unavailable&&<p role="alert">Last known state only. Changes are disabled until the next successful refresh.</p>}
  <div className="lc-steward-content">
   <dl className="lc-steward-status">
    <div><dt>Requested</dt><dd>{projection.requested_mode}</dd></div>
    <div><dt>Applied</dt><dd>{projection.applied_mode}</dd></div>
    <div><dt>Effective</dt><dd>{projection.effective_mode}</dd></div>
    <div><dt>Scanner ACK</dt><dd>{STEWARD_ACK_STATES[ack.state]??ack.state}</dd></div>
   </dl>
   {ack.state!=="NO_CONFIG"&&<p>ACK revision: {ack.matches_revision?"matches current revision":ack.revision?"does not match current revision":"awaiting scanner"}{ack.revision?` · ${ack.revision.slice(0,12)}`:""}{ack.at_utc?` · ${ack.at_utc}`:""}</p>}
   {projection.effective_reason==="STEWARD_FAIL_SAFE_SHADOW"&&<p>Shadow is the default. No saved revision needs scanner acknowledgement.</p>}
   <p>Steward can rank candidates or demote them to Shadow. It cannot change positions or risk limits.</p>
   {breakdown&&<p>Scoped outcomes: <b>{breakdown.real_outcomes} real</b> · <b>{breakdown.shadow_outcomes} shadow</b>. Evidence alone does not activate Steward.</p>}
   <details><summary>Revision, advisory and evidence</summary>
    <p>Revision: {projection.revision.slice(0,12)} · {projection.effective_reason}</p>
    <p>Advisory: {projection.advisory.state}{projection.advisory.expires_at_utc?` · ${projection.advisory.expired?"expired":"expires"} ${projection.advisory.expires_at_utc}`:""}</p>
    <p>{projection.evidence.state} · {projection.evidence.reason}</p>
   </details>
   <div className="lc-steward-actions">
    <label>Steward mode{" "}
     <select aria-label="Steward mode" value={mode} disabled={locked} onChange={event=>{edited.current=true;setPreview(null);setMessage("");setError(null);setMode(event.target.value==="ACTIVE"?"ACTIVE":"SHADOW")}}>
      <option value="SHADOW">SHADOW (fail-safe)</option>
      <option value="ACTIVE">ACTIVE (rank/demote only)</option>
     </select>
    </label>
    <p>ACTIVE requires FOREX_AI_STEWARD_MODE=RANKING_ACTIVE ceiling, authenticated Owner preview/CAS/apply, exact revision scanner ACK, and valid scoped real outcome evidence.</p>
    <button type="button" disabled={locked} onClick={()=>void startPreview()}>Preview Steward configuration</button>
   </div>
   {preview&&<div className="lc-strategy-detail" role="region" aria-label="Confirm Steward configuration">
    <p>{preview.current_revision===projection.revision?"Preview":"Configuration changed; preview again"}: {preview.mode} · {preview.internal_mode} · preview rev {preview.current_revision.slice(0,12)}</p>
    {preview.warnings.map((warning,index)=><p key={index}>{warning}</p>)}
    {(preview.blockers||[]).map((blocker,index)=><p key={blocker+index} role="alert">{blocker}</p>)}
    <button type="button" disabled={locked||!preview.can_apply||preview.current_revision!==projection.revision} onClick={()=>void apply()}>Confirm and apply Steward</button>
    <button type="button" disabled={busy} onClick={()=>setPreview(null)}>Cancel</button>
   </div>}
   {message&&<p role="status">{message}</p>}
   {error&&<OwnerErrorNotice error={error.cause} fallback={error.fallback}/>}
   <button type="button" ref={historyOpener} aria-haspopup="dialog" aria-controls="steward-history-dialog"
    onClick={()=>setHistoryOpen(true)}>View Steward history</button>
   <dialog ref={historyDialog} id="steward-history-dialog" className="lc-steward-history"
    aria-labelledby="steward-history-title" onCancel={event=>{event.preventDefault();setHistoryOpen(false)}}
    onClose={event=>{if(!event.currentTarget.open)historyOpener.current?.focus()}}>
    <header className="lc-steward-history-header">
     <h2 id="steward-history-title">Steward history</h2>
     <button type="button" onClick={()=>setHistoryOpen(false)}>Close history</button>
    </header>
    <p>Read-only · {history.total} entries</p>
    {history.items.length===0?<p>No Steward recommendations yet.</p>:
     <table>
      <thead><tr><th>UTC</th><th>Strategy</th><th>Regime / Session</th><th>Evidence</th><th>Recommendation / Reason</th><th>Admission change</th></tr></thead>
      <tbody>{history.items.map((item,index)=><tr key={item.at_utc+"-"+item.strategy_id+"-"+index}>
       <td>{item.at_utc}</td>
       <td>{item.symbol?item.symbol+" · ":""}{item.strategy_id}</td>
       <td>{item.regime} / {item.session}</td>
       <td>{item.evidence_count} · real {item.evidence_origin.real} / shadow {item.evidence_origin.shadow}</td>
       <td>{item.recommendation} · {item.reason}</td>
       <td>{item.admission_change}</td>
      </tr>)}</tbody>
     </table>}
    <div className="lc-steward-actions">
     <button type="button" disabled={busy||history.page<=1} onClick={()=>setPage(Math.max(1,history.page-1))}>Previous page</button>
     <span>Page {history.page}/{Math.max(1,history.pages)}</span>
     <button type="button" disabled={busy||history.page>=history.pages} onClick={()=>setPage(history.page+1)}>Next page</button>
    </div>
   </dialog>
  </div>
 </section>;
}

export function StrategyControls({owner,pollMs,config,readiness}:{owner:boolean;pollMs:number;config:UIConfig;readiness?:ExecutionReadinessPayload|null}){
 const [expanded,setExpanded]=useState<Set<string>>(new Set()),[ranking,setRanking]=useState<Ranking|null>(null),[rankError,setRankError]=useState<{cause:unknown}|null>(null);
 const [ackLate,setAckLate]=useState(false);
 useEffect(()=>{
  let disposed=false,timer:ReturnType<typeof setTimeout>,generation=0;
  const poll=async()=>{
   const requestGeneration=++generation;
   try{
    const response=await fetch("/api/strategy-ranking",{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
     if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
    const data:Ranking=await response.json();
     if(data?.source!=="forex_ai_strategy_ranking"||!Array.isArray(data.strategies))throw Error("INVALID_STRATEGY_RANKING");
     if(!disposed&&requestGeneration===generation){setRanking(data);setRankError(null)}
    }catch(cause){if(!disposed&&requestGeneration===generation)setRankError({cause})}
   if(!disposed&&requestGeneration===generation)timer=setTimeout(()=>void poll(),pollMs);
  };
  const reset=()=>{clearTimeout(timer);setRanking(null);void poll()};
  const storage=(event:StorageEvent)=>{if(event.key==="forex-ai-session-reset")reset()};
  window.addEventListener("session-reset",reset);
  window.addEventListener("storage",storage);
  void poll();return()=>{disposed=true;generation++;clearTimeout(timer);window.removeEventListener("session-reset",reset);window.removeEventListener("storage",storage)};
 },[pollMs]);
 const [state,setState]=useState<State|null>(null),[error,setError]=useState<StrategyError|null>(null),[errorStrategyId,setErrorStrategyId]=useState<string|null>(null);
 const [readbackError,setReadbackError]=useState<{cause:unknown}|null>(null);
 const [stateError,setStateError]=useState<{cause:unknown}|null>(null);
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
   if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
  const data=await response.json();
   if(data?.source!=="active_strategy_config"||typeof data.revision!=="string"||!Array.isArray(data.strategies))throw Error("INVALID_STRATEGY_STATE");
  if(!acceptState(data))return;
  const request=pendingRef.current;
  // A GET can show the new mode before our POST has actually confirmed it.
  if(request?.revision&&data.applied&&data.revision===request.revision&&data.strategies.some((s:Strategy)=>s.id===request.id&&s.desired_mode===request.mode)){
   setPending(null);pendingRef.current=null;
  }
  }finally{refreshing.current=false}
 },[acceptState]);
 useEffect(()=>{
  let disposed=false;
  const poll=()=>void refresh().then(()=>{if(!disposed){setStateError(null);setErrorStrategyId(null);setReadbackError(null)}})
   .catch(cause=>{if(!disposed)setStateError({cause});});
  poll();const timer=setInterval(poll,pending?config.layout.ackPollMs:pollMs);return()=>{disposed=true;clearInterval(timer)};
 },[refresh,pollMs,!!pending,config.layout.ackPollMs]);
 useEffect(()=>{setAckLate(false);if(!pending)return;const timer=setTimeout(()=>setAckLate(true),config.layout.ackWarningMs);return()=>clearTimeout(timer)},[pending?.id,config.layout.ackWarningMs]);
 const toggle=async(strategy:Strategy)=>{
  if(!owner||!state||pendingRef.current)return;
  const currentOn=(strategy.saved_mode??strategy.desired_mode)==="trade"&&!strategy.certificate_block_reason;
  if(!currentOn&&strategy.trade_allowed===false)return;
  if(!currentOn&&deriveInstanceTruth(strategy,state,readiness,pending).scopeBlockReason)return;
   const mode=currentOn?"shadow":"trade";
  const request={id:strategy.id,mode};setPending(request);pendingRef.current=request;setError(null);setErrorStrategyId(null);setReadbackError(null);
  let saved=false;
  try{
   const response=await fetch("/api/strategy-mode",{method:"POST",credentials:"same-origin",
    headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({strategy_id:strategy.id,run_mode:mode,revision:state.revision,instance_fingerprint:strategy.parameters_fingerprint,verify_ack:true}),
    signal:AbortSignal.timeout(35000)});
   if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
   const result=await response.json();
   if(!result?.ok)throw operatorRequestError(result,response.status);
   if(typeof result.result?.revision!=="string"||!result.result.revision)throw Error("INVALID_STRATEGY_STATE");
   saved=true;
   const acknowledgedRequest={...request,revision:result.result.revision};
   pendingRef.current=acknowledgedRequest;setPending(acknowledgedRequest);
   // Keep a newer GET in the UI, but an exact successful POST still completes this request.
   acceptState(result.result);
   if(result.result.ack_verified===true&&result.result.applied===true&&
     result.result.strategies?.some((s:Strategy)=>s.id===request.id&&s.desired_mode===request.mode)){
     setPending(null);pendingRef.current=null;
   }
   await refresh();
  }catch(cause){
   setError({cause,fallback:saved?"Đã lưu chế độ chiến lược nhưng không đọc lại được trạng thái.":"Chưa xác minh được thay đổi chế độ chiến lược."});
   setErrorStrategyId(strategy.id);
   // Re-read authority after a lost response; never invent an ON/OFF rollback.
   try{await refresh()}catch(cause){if(!saved)setReadbackError({cause});}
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
       {truth.scopeBlockReason&&<StrategyBlocker reason={truth.scopeBlockReason} fallback={SCOPE_BLOCKERS.get(truth.scopeBlockReason)??"Phạm vi giao dịch chưa hợp lệ."}/>}
       {truth.certificateBlockReason&&<StrategyBlocker reason={truth.certificateBlockReason} fallback={CERTIFICATE_BLOCKERS.get(truth.certificateBlockReason)??"Chưa xác minh được quyền giao dịch của chiến lược."}/>}
       {s.trade_allowed===false&&!truth.scopeBlockReason&&!truth.certificateBlockReason&&<span className="lc-strategy-ack">{s.package_state==="VERIFIED_PIN"?"PACKAGE · PIN VERIFIED":"SHADOW ONLY"}</span>}
       {waiting&&<span className="lc-strategy-ack" role="status" aria-label={formatAckStatusLabel(truth,ackLate)}>{ackLate?"Xác nhận áp dụng đang chậm":"Đang chờ xác nhận áp dụng"}</span>}
      <button type="button" role="switch" aria-label={"Trade "+(TITLES[s.id]||s.id)} aria-checked={on}
        disabled={s.trade_allowed===false||!owner||!!pending||(errorStrategyId===s.id)||!!stateError||(!on&&(state?.compatible===false||Boolean(truth.scopeBlockReason)))}
       className="lc-strategy-switch" onClick={()=>void toggle(s)}><span/></button>
     </div></div>
    {open&&<div className="lc-strategy-detail" id={"strategy-detail-"+s.id}>
     <p>{strategyName} · MODE: {truth.effectiveMode}</p>
      <p>INSTANCE SHADOW PnL: {instanceStats?(instanceStats.net_pnl!=null&&ranking?.currency?instanceStats.net_pnl.toFixed(2)+" "+ranking.currency:instanceStats.shadow_net_unavailable?"UNAVAILABLE":"NO CLOSED OUTCOMES"):"UNAVAILABLE"}
      {" · WR: "}{instanceStats?.shadow_wr!=null?instanceStats.shadow_wr.toFixed(1)+"%":"N/A"}
       {" · Entries: "}{instanceStats?(instanceStats.shadow_signals??instanceStats.shadow_orders??"N/A"):"UNAVAILABLE"}{instanceStats&&" (simulated)"}</p>
      {!!instanceStats?.shadow_net_unavailable&&<p>{instanceStats.shadow_net_unavailable} kết quả Shadow chưa đủ bằng chứng PnL ròng.</p>}
      {!!instanceStats&&!!(instanceStats.shadow_tp||instanceStats.shadow_sl||instanceStats.shadow_be||instanceStats.shadow_time||instanceStats.shadow_gap||instanceStats.shadow_expired||instanceStats.shadow_pin_changed)&&
       <p>SHADOW OUTCOMES · TP {instanceStats.shadow_tp??0} · SL {instanceStats.shadow_sl??0} · BE {instanceStats.shadow_be??0} · TIME {instanceStats.shadow_time??0} · GAP {instanceStats.shadow_gap??0} · EXPIRED {instanceStats.shadow_expired??0}{instanceStats.shadow_pin_changed?` · PIN_CHANGED ${instanceStats.shadow_pin_changed}`:""} · WR counts TP/(TP+SL+GAP)</p>}
     {owner&&<OperatingProfileEditor strategy={s} state={state!} owner={owner} onSaved={refresh}/>}
     <div className="lc-strategy-profile-block">
       <p>Hồ sơ vốn · {(s.capital_profile?.taxonomy||"original").toUpperCase()} · {PROFILE_STATES.get(s.capital_profile?.status??"UNAVAILABLE")}{s.capital_profile?.sizing_mode?" · SIZING: "+s.capital_profile.sizing_mode.toUpperCase():""}{s.capital_profile?.risk_per_trade_pct!=null?" · Rủi ro: "+s.capital_profile.risk_per_trade_pct+"%":""}</p>
       {s.capital_profile?.status==="UNAVAILABLE"&&<>
        <OwnerErrorNotice error={s.capital_profile.reason} fallback="Chưa đủ dữ liệu tài khoản để xác minh hồ sơ vốn."/>
         {!s.capital_profile.owner_sizing_budget&&s.capital_profile.operating_profile?.risk_per_trade_pct!=null&&<p>Rủi ro đã lưu: {s.capital_profile.operating_profile.risk_per_trade_pct}%</p>}
       </>}
      {s.parameters&&typeof s.parameters==="object"&&<>
       {s.editable_financial_keys&&s.editable_financial_keys.length>0&&<p className="lc-editable-keys">FINANCIAL INPUTS · {s.editable_financial_keys.join(", ")}</p>}
       {s.locked_alpha_keys&&s.locked_alpha_keys.length>0&&<p className="lc-locked-keys">LOCKED ALPHA · {s.locked_alpha_keys.length} parameters immutable</p>}
      </>}
     </div>
     {scopedSymbols.length===1&&<div className="lc-certification-block">
      <strong>CERTIFICATION · {scopedSymbols[0]}</strong>
      {s.certificate?<>
        <div>Trạng thái · {CERTIFICATE_STATES.get(s.certificate.status)??CERTIFICATE_BLOCKERS.get(s.certificate.status)??"Chưa xác định"}</div>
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
   {state?.stale_shadow_inventory?.state==="AVAILABLE"&&state.stale_shadow_inventory.count>0&&
    <section className="lc-strategy-group" aria-label="Stale SHADOW scope inventory">
     <h3 className="lc-strategy-group-title">STALE SHADOW SCOPES - INVENTORY ONLY - {state.stale_shadow_inventory.count}</h3>
     <div className="lc-strategy-detail" role="status">
      <p>OPEN rows from a replaced pin/config stay OPEN; read-only inventory, no close/reassign, no PnL or slot effect.</p>
      <ul>{state.stale_shadow_inventory.items.map(item=>
       <li key={item.scope_id+":"+item.candidate_id}>{item.symbol} - {item.instance_id} - {item.strategy_id} - {item.candidate_id} - config {item.config_fingerprint.slice(0,12)} - scope {item.scope_id.slice(0,12)} - {item.status??"OPEN"}</li>)}</ul>
     </div>
    </section>}
   {SHOW_PORTFOLIO_BANNER&&<PortfolioComplianceBanner pollMs={pollMs}/>}
   {rankError&&<OwnerErrorNotice error={rankError.cause} fallback="Không tải được bảng xếp hạng chiến lược."/>}
   {stateError&&<OwnerErrorNotice error={stateError.cause} fallback="Không đọc được trạng thái chiến lược; các nút điều khiển đang tạm khóa."/>}
   {error&&<OwnerErrorNotice error={error.cause} fallback={error.fallback}/>}
   {readbackError&&<OwnerErrorNotice error={readbackError.cause} fallback="Không đọc lại được trạng thái sau yêu cầu đổi chế độ."/>}
 </section>;
}
