import {useState} from "react";
import {releaseHeaders} from "./release";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import type {StrategyControlItem,StrategyControlsState as State} from "./types";

type Draft={
 risk:string;sizing:string;fixed:string;level:string;basis:string;allocated:string;
 deriskMode:string;deriskAfter:string;deriskFactor:string;deriskMin:string;
 capsOrders:string;capsRisk:string;capsTotal:string;capsDaily:string;capsWeekly:string;capsDrawdown:string;
 taxonomy:string;
};
const text=(value:unknown)=>value==null?"":String(value);

function initial(strategy:StrategyControlItem):Draft{
 const profile=(strategy.capital_profile?.operating_profile??{}) as Record<string,unknown>;
 const derisk=(profile.derisk??{}) as Record<string,unknown>;
 const caps=(profile.caps??{}) as Record<string,unknown>;
 return {
  taxonomy:text(profile.taxonomy||"personal"),
  risk:text(profile.risk_per_trade_pct??strategy.capital_profile?.risk_per_trade_pct),
  sizing:text(profile.sizing_mode??strategy.capital_profile?.sizing_mode),
  fixed:text(profile.fixed_volume??strategy.capital_profile?.fixed_volume),
  level:text(profile.level_policy??(strategy.capital_profile?.level_policy&&strategy.capital_profile.level_policy!=="UNAVAILABLE"?strategy.capital_profile.level_policy:"")),
  basis:text(profile.capital_basis??strategy.capital_profile?.capital_basis??"equity"),
  allocated:text(profile.allocated_capital_amount),
  deriskMode:text(derisk.mode),
  deriskAfter:text(derisk.de_risk_after_losses),
  deriskFactor:text(derisk.de_risk_factor),
  deriskMin:text(derisk.min_effective_risk_pct),
  capsOrders:text(caps.max_active_orders),
  capsRisk:text(caps.max_risk_per_trade_pct),
  capsTotal:text(caps.max_total_open_risk_pct),
  capsDaily:text(caps.daily_loss_limit_pct),
  capsWeekly:text(caps.weekly_loss_limit_pct),
  capsDrawdown:text(caps.max_drawdown_pct),
 };
}

/** Owner financial Operating Profile editor; never edits Original Preset/Alpha. */
export function OperatingProfileEditor({strategy,state,owner,onSaved}:{
 strategy:StrategyControlItem;state:State;owner:boolean;onSaved:()=>Promise<void>|void;
}){
 const [draft,setDraft]=useState<Draft>(()=>initial(strategy));
 const [busy,setBusy]=useState(false),[message,setMessage]=useState("");
 const [validationError,setValidationError]=useState("");
 const [error,setError]=useState<{cause:unknown;fallback:string}|null>(null);
 if(!owner)return null;
 if(strategy.capital_profile?.owner_sizing_budget)return <div className="lc-profile-editor" role="group" aria-label={"Operating Profile "+strategy.id}>
  <strong>OPERATING PROFILE</strong>
  <p>Risk tính lot lấy từ Max Risk/Trade ở cấu hình tài khoản.</p>
 </div>;
 const set=(key:keyof Draft)=>(event:{target:{value:string}})=>setDraft({...draft,[key]:event.target.value});
 const field=(key:keyof Draft,label:string,hint:string,type="text",options?:[string,string][],unit?:string)=>
  <label className="lc-profile-field">
   <span className="lc-profile-label">{label}{unit&&<em>{unit}</em>}</span>
   {options?<select value={draft[key]} onChange={set(key)} aria-label={label}>
    {options.map(([value,text])=><option key={value} value={value}>{text}</option>)}
   </select>:<input type={type} step={type==="number"?"any":undefined} value={draft[key]}
    onChange={set(key)} aria-label={label} placeholder={hint}/>}
   <small className="lc-profile-hint">{hint}</small>
  </label>;
 const positive=(raw:string,label:string)=>{
  const value=Number(raw.replace(",","."));
  if(!Number.isFinite(value)||value<=0)throw Error(`Nhập số lớn hơn 0 cho mục ${label}.`);
  return value;
 };
 const save=async()=>{
  if(busy||!state.revision)return;
  setValidationError("");setError(null);setMessage("");
  const profile:Record<string,unknown>={taxonomy:draft.taxonomy||"personal"};
  try{
   profile.sizing_mode=draft.sizing||null;
   if(draft.sizing==="fixed_lot"){
    profile.risk_per_trade_pct=null;
     profile.fixed_volume=draft.fixed.trim()?positive(draft.fixed,"khối lượng cố định"):null;
   }else{
      profile.risk_per_trade_pct=draft.risk.trim()?positive(draft.risk,"tỷ lệ rủi ro mỗi lệnh"):null;
    profile.fixed_volume=null;
   }
   profile.level_policy=draft.level||null;
   profile.capital_basis=draft.basis||"equity";
   profile.allocated_capital_amount=draft.basis==="allocated"&&draft.allocated.trim()?draft.allocated.trim():null;
   if(draft.deriskMode){
    if(draft.deriskMode==="allow_derisk"&&(!draft.deriskAfter.trim()||!draft.deriskFactor.trim()||!draft.deriskMin.trim()))
     throw Error("Để tự giảm rủi ro, nhập số lệnh thua, hệ số giảm và tỷ lệ rủi ro tối thiểu.");
    profile.derisk=draft.deriskMode==="allow_derisk"?{
     mode:"allow_derisk",de_risk_after_losses:positive(draft.deriskAfter,"số lệnh thua"),
     de_risk_factor:positive(draft.deriskFactor,"hệ số giảm"),min_effective_risk_pct:positive(draft.deriskMin,"tỷ lệ rủi ro tối thiểu"),
    }:{mode:"exact_risk"};
   }else profile.derisk=null;
   const caps:Record<string,unknown>={};
   if(draft.capsOrders.trim())caps.max_active_orders=positive(draft.capsOrders,"số lệnh tối đa");
   if(draft.capsRisk.trim())caps.max_risk_per_trade_pct=positive(draft.capsRisk,"giới hạn rủi ro mỗi lệnh");
   if(draft.capsTotal.trim())caps.max_total_open_risk_pct=positive(draft.capsTotal,"giới hạn tổng rủi ro lệnh mở");
   if(draft.capsDaily.trim())caps.daily_loss_limit_pct=positive(draft.capsDaily,"giới hạn lỗ ngày");
   if(draft.capsWeekly.trim())caps.weekly_loss_limit_pct=positive(draft.capsWeekly,"giới hạn lỗ tuần");
   if(draft.capsDrawdown.trim())caps.max_drawdown_pct=positive(draft.capsDrawdown,"giới hạn sụt giảm vốn");
   profile.caps=Object.keys(caps).length?caps:null;
  }catch(cause){setValidationError(cause instanceof Error?cause.message:"Kiểm tra lại các giá trị đã nhập.");return;}
  setBusy(true);
  let saved=false;
  try{
   const response=await fetch("/api/owner/instance-config",{method:"POST",credentials:"same-origin",
    signal:AbortSignal.timeout(35000),
    headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({instance_id:strategy.id,instance_fingerprint:strategy.parameters_fingerprint,
     revision:state.revision,operating_profile:profile,verify_ack:true})});
   if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
   const data=await response.json();
   if(!data?.ok)throw operatorRequestError(data,response.status);
   saved=true;
   setMessage(data.result?.ack_verified?"Đã lưu · tiến trình giao dịch đã xác nhận áp dụng.":"Đã lưu · đang chờ tiến trình giao dịch xác nhận.");
   await onSaved();
  }catch(cause){setError({cause,fallback:saved?"Đã lưu hồ sơ nhưng không đọc lại được trạng thái.":"Không xác minh được việc lưu hồ sơ vận hành."});}
  finally{setBusy(false);}
 };
 return <div className="lc-profile-editor" role="group" aria-label={"Operating Profile "+strategy.id}>
  <header className="lc-profile-head">
   <strong>OPERATING PROFILE</strong>
   <small>Only financial inputs change here. Original Preset and Alpha parameters stay immutable.</small>
  </header>

  <fieldset className="lc-profile-section">
   <legend>Position sizing</legend>
   <div className="lc-profile-grid">
     {field("risk","Risk per trade","Percent of capital risked on one entry","number",undefined,"%")}
   </div>
  </fieldset>

  <div className="lc-profile-actions">
   <button type="button" disabled={busy||!state.revision} onClick={()=>void save()}>
    {busy?"SAVING…":"SAVE OPERATING PROFILE"}
   </button>
   {message&&<span role="status" className="lc-profile-message">{message}</span>}
   {validationError&&<span role="alert" className="lc-control-error">{validationError}</span>}
   {error&&<OwnerErrorNotice error={error.cause} fallback={error.fallback}/>}
  </div>
 </div>;
}
