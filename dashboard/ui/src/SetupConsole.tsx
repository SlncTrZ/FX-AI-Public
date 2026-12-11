import {useCallback,useEffect,useRef,useState} from "react";
import "./setup-console.css";
import {releaseHeaders} from "./release";
import {LevelBandsEditor,makeLevelDraft,serializeLevelDraft} from "./LevelBandsEditor";
import type {LevelBand,LevelBandDraft} from "./LevelBandsEditor";

type WorkTab="trading"|"infra";
type SectionKey="risk"|"decision"|"notifications"|"level";
type PublicValue=string|number|boolean|null|LevelBand[];
type SectionData={
 status:string;revision:string|null;fields:Record<string,PublicValue>;
 descriptions?:Record<string,string>;
};
type SetupSnapshot={
 schema_version:number;sections:Record<SectionKey,SectionData>;
 secrets:{api_id_set:boolean;api_hash_set:boolean;session_present:boolean;bot_token_set?:boolean;bot_chat_id_set?:boolean;bot_ready?:boolean};
 readiness:{core_config:string;journal:string;broker:string;trading:string};
};
type ServiceState={
 name:string;unit:string;status:string;kind?:"daemon"|"timer";role?:string;
 timer_unit?:string|null;timer_active?:string|null;next_elapse?:string|null;
 impact_note?:string;executor_sensitive?:boolean;self_disruptive?:boolean;
};
type RuntimeServiceSnapshot={infrastructure?:string;services:ServiceState[]};
type ExecutionSwitchStatus={
 enabled:boolean;source:string;env_present:boolean;config_enabled:boolean|null;
 override_present:boolean;override_valid:boolean;warnings:string[];
};
type ProviderRole="decision"|"reasoning"|"vision";
type ProviderSlot="primary"|"fallback1"|"fallback2";
type ProviderSlotState={endpoint:string;model:string;api_key_set:boolean;api_key_display:string};
type ProviderDraftSlot={endpoint:string;model:string;api_key:string};
type ProviderSnapshot={
 saved_at_utc:string|null;worker_applied:boolean;worker_applied_note:string;
 roles:Record<ProviderRole,Record<ProviderSlot,ProviderSlotState>>;
};
type BotSettingsSnapshot={
 chat_id:string;bot_token_set:boolean;bot_token_display:string;ready:boolean;
 worker_applied:boolean;worker_applied_note:string;
};
const PROVIDER_ROLES:Array<[ProviderRole,string]>=[
 ["decision","Decision Model"],["reasoning","Reasoning Model"],["vision","Vision Model"],
];
const PROVIDER_SLOTS:Array<[ProviderSlot,string]>=[
 ["primary","Model chính"],["fallback1","Fallback 1"],["fallback2","Fallback 2"],
];
const SECRET_MASK="••••••••••••••••";
type MT5Preview={
 status:string;fingerprint:string;current_bound_fingerprint?:string|null;
 symbol_candidates?:Record<string,string[]>;
 algo_trading?:boolean|null;
 identity:{login:number;server:string;currency:string};
 equity:string;persisted:false;
};
const KEYS:SectionKey[]=["risk","level","decision","notifications"];
const SECTION_LABELS:Record<SectionKey,string>={
 risk:"RISK MONITOR",level:"LEVEL BANDS",decision:"MODEL & FALLBACK",notifications:"TELEGRAM",
};
const RISK_MONITOR_KEYS=new Set([
 "max_risk_per_trade_pct","max_active_orders","daily_loss_limit_pct","weekly_loss_limit_pct"]);
const INT_KEYS=new Set(["max_active_orders","max_tick_age_seconds","max_spread_points","max_slippage_points","invocation.max_calls_per_day"]);
const DECIMAL_KEYS=new Set(["max_risk_per_trade_pct","max_total_open_risk_pct","max_correlated_risk_pct",
 "daily_loss_limit_pct","weekly_loss_limit_pct","max_drawdown_pct","min_margin_reserve_pct","invocation.max_cost_usd_per_day"]);
async function readJSON<T>(path:string,options?:RequestInit):Promise<T>{
 const response=await fetch(path,{cache:"no-store",...options});
 const data=await response.json();
 if(!response.ok)throw Error(String(data?.error??"HTTP "+response.status));
 return data as T;
}
function normalize(key:string,value:string|boolean):string|number|boolean {
 if(typeof value==="boolean")return value;
 if(INT_KEYS.has(key)){
  if(!/^[0-9]{1,6}$/.test(value))throw Error("Enter a whole number for "+fieldLabel(key));
  return Number(value);
 }
 if(DECIMAL_KEYS.has(key)){
  if(!/^(?:[0-9]+)(?:\.[0-9]+)?$/.test(value))throw Error("Enter a valid number for "+fieldLabel(key));
  return value;
 }
 return value;
}
type FieldPresentation={label:string;help:string;unit?:string};
const FIELD_PRESENTATION:Record<string,FieldPresentation>={
 max_risk_per_trade_pct:{label:"Max Risk/Trade (%)",help:"Reference risk limit per trade. Each strategy can have its own sizing rules.",unit:"%"},
 max_total_open_risk_pct:{label:"Max Open Risk (%)",help:"Reference limit for the total risk of open positions.",unit:"%"},
 max_correlated_risk_pct:{label:"Max Correlated Risk (%)",help:"Reference limit for positions exposed to similar market moves.",unit:"%"},
 max_active_orders:{label:"Max Active Orders",help:"Reference order limit. Strategy-specific limits still apply."},
 daily_loss_limit_pct:{label:"Daily Loss Limit (%)",help:"Maximum daily loss reference, as a percentage.",unit:"%"},
 weekly_loss_limit_pct:{label:"Weekly Loss Limit (%)",help:"Maximum weekly loss reference, as a percentage.",unit:"%"},
 max_drawdown_pct:{label:"Max Drawdown (%)",help:"Maximum account drawdown reference.",unit:"%"},
 min_margin_reserve_pct:{label:"Min Margin Reserve (%)",help:"Margin held back to help protect account liquidity.",unit:"%"},
 max_tick_age_seconds:{label:"Max Quote Age (sec)",help:"Oldest acceptable broker quote before it is considered stale.",unit:"sec"},
 max_spread_points:{label:"Max Spread (points)",help:"Maximum allowed bid/ask spread.",unit:"pts"},
 max_slippage_points:{label:"Max Slippage (points)",help:"Maximum allowed execution slippage.",unit:"pts"},
 notify_user_id:{label:"Telegram User ID",help:"User ID that receives system notifications."},
 notify_channel_id:{label:"Telegram Channel ID",help:"Optional channel ID that receives notifications."},
};
function fieldLabel(key:string):string{
 return FIELD_PRESENTATION[key]?.label??key.replace(/[._]/g," ").replace(/\b\w/g,character=>character.toUpperCase());
}
const briefState=(kind:"core"|"journal"|"broker"|"trading",raw:string|undefined):string=>{
 if(!raw)return "—";
 if(kind==="trading"){
  if(raw==="CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED")return "ARMED · CHECK GATES";
  if(raw.includes("DISARM")||raw.includes("DISABLED"))return "DISARMED";
  if(raw.includes("ARMED"))return "ARMED";
 }
 const lookup:Record<string,string>={READY:"READY",NOT_CHECKED:"NOT CHECKED",CONNECTED:"CONNECTED",
  UNAVAILABLE:"UNAVAILABLE",NOT_CONNECTED:"OFFLINE",MISSING:"MISSING",UNKNOWN:"UNKNOWN"};
 if(lookup[raw])return lookup[raw];
 if(raw.startsWith("READY"))return "READY";
 return raw.replaceAll("_"," ").slice(0,23);
};
const surface:React.CSSProperties={background:"#0b131c",border:"1px solid rgba(0,242,254,.15)",borderRadius:"6px",padding:"12px"};
const muted:React.CSSProperties={color:"#94adbf",fontSize:"11px",lineHeight:1.55};
export function SetupConsole({owner}:{owner:boolean}){
 const [workTab,setWorkTab]=useState<WorkTab>("trading");
 const [snapshot,setSnapshot]=useState<SetupSnapshot|null>(null);
 const [services,setServices]=useState<RuntimeServiceSnapshot|null>(null);
 const [section,setSection]=useState<SectionKey>("risk");
 const [draft,setDraft]=useState<Record<string,string|boolean>>({});
 const [levelDraft,setLevelDraft]=useState<LevelBandDraft[]>([]);
 const [preview,setPreview]=useState<MT5Preview|null>(null);
 const [execSwitch,setExecSwitch]=useState<ExecutionSwitchStatus|null>(null);
 const [execBusy,setExecBusy]=useState(false);
 const [algoBusy,setAlgoBusy]=useState(false);
 const [svcBusy,setSvcBusy]=useState<string|null>(null);
 const [pendingSvc,setPendingSvc]=useState<{service:ServiceState;action:string}|null>(null);
 const [tgTestBusy,setTgTestBusy]=useState(false);
 const [providerSaved,setProviderSaved]=useState<ProviderSnapshot|null>(null);
 const [providerDraft,setProviderDraft]=useState<Record<ProviderRole,Record<ProviderSlot,ProviderDraftSlot>>>({
  decision:{primary:{endpoint:"",model:"",api_key:""},fallback1:{endpoint:"",model:"",api_key:""},fallback2:{endpoint:"",model:"",api_key:""}},
  reasoning:{primary:{endpoint:"",model:"",api_key:""},fallback1:{endpoint:"",model:"",api_key:""},fallback2:{endpoint:"",model:"",api_key:""}},
  vision:{primary:{endpoint:"",model:"",api_key:""},fallback1:{endpoint:"",model:"",api_key:""},fallback2:{endpoint:"",model:"",api_key:""}},
 });
 const [providerTests,setProviderTests]=useState<Record<string,{ok:boolean;label:string}>>({});
 const [providerBusy,setProviderBusy]=useState(false);
 const [providerTestingKey,setProviderTestingKey]=useState<string|null>(null);
 const [providerNotice,setProviderNotice]=useState("");
 const [collapsedRoles,setCollapsedRoles]=useState<Record<ProviderRole,boolean>>({decision:false,reasoning:false,vision:false});
 const [botSaved,setBotSaved]=useState<BotSettingsSnapshot|null>(null);
 const [botChatId,setBotChatId]=useState("");
 const [botToken,setBotToken]=useState("");
 const [botBusy,setBotBusy]=useState(false);
 const [botNotice,setBotNotice]=useState("");
 const [showBindConfirm,setShowBindConfirm]=useState(false);
 const [showSwitchConfirm,setShowSwitchConfirm]=useState(false);
 const [switchRequestId,setSwitchRequestId]=useState("");
 const [switchMapping,setSwitchMapping]=useState<Record<string,string>>({});
 const [showActiveAllConfirm,setShowActiveAllConfirm]=useState(false);
 const [activeAllBusy,setActiveAllBusy]=useState(false);
 const [disarmNotice,setDisarmNotice]=useState<string|null>(null);
 const [mt5Server,setMt5Server]=useState("");
 const [mt5Login,setMt5Login]=useState("");
 const [mt5Password,setMt5Password]=useState("");
 const [mt5LoginBusy,setMt5LoginBusy]=useState(false);
 const bindTriggerRef=useRef<HTMLButtonElement>(null);
 const bindDialogRef=useRef<HTMLElement>(null);
 const [busy,setBusy]=useState(false),[error,setError]=useState(""),[message,setMessage]=useState("");
 const busyRef=useRef(busy);busyRef.current=busy;
 const liveArmed=snapshot?.readiness.trading==="CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED";
 useEffect(()=>{
  if(!showBindConfirm)return;
  const opener=bindTriggerRef.current;
  const modal=bindDialogRef.current;
  const buttons=()=>Array.from(modal?.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")??[]);
  buttons()[0]?.focus();
  const onKey=(event:KeyboardEvent)=>{
   if(event.key==="Escape"){
    event.preventDefault();event.stopImmediatePropagation();
    if(!busyRef.current)setShowBindConfirm(false);
   }else if(event.key==="Tab"){
    const choices=buttons();
    if(!choices.length)return;
    const current=choices.indexOf(document.activeElement as HTMLButtonElement);
    const next=event.shiftKey?(current<=0?choices.length-1:current-1)
      :(current===choices.length-1?0:current+1);
    event.preventDefault();event.stopImmediatePropagation();
    choices[next].focus();
   }
  };
  document.addEventListener("keydown",onKey,true);
  return()=>{document.removeEventListener("keydown",onKey,true);if(opener?.isConnected)opener.focus();};
 },[showBindConfirm]);
 const refreshServices=useCallback(async()=>{
  try{
   if(owner){
    try{setServices(await readJSON<RuntimeServiceSnapshot>("/api/owner/services"));return;}
    catch{/* Fall back to public /api/status service summary */}
   }
   setServices(await readJSON<RuntimeServiceSnapshot>("/api/status"));
  }catch{setServices(null);}
 },[owner]);
 const runServiceAction=async(unit:string,action:string)=>{
  if(!owner||svcBusy)return;
  setSvcBusy(unit);setError("");setMessage("");
  try{
   const res=await readJSON<{ok:boolean;result:{outcome:string;error?:string|null;after?:{status:string}}}>("/api/owner/service-control",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({unit,action}),
   });
   setMessage(`${unit} · ${action}: ${res.result.outcome}${res.result.after?.status?" ("+res.result.after.status+")":""}`);
   setPendingSvc(null);
   await refreshServices();
  }catch(e){setError("Chưa xác minh: "+String(e));}finally{setSvcBusy(null)}
 };
 const runActiveAll=async()=>{
  if(!owner||activeAllBusy)return;
  setActiveAllBusy(true);setError("");setMessage("");
  try{
   await readJSON("/api/owner/service-active-all",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({}),
   });
   setShowActiveAllConfirm(false);
   setMessage("Đã kích hoạt toàn bộ service & timer. Đang tải lại giao diện…");
   window.setTimeout(()=>{try{window.location.reload();}catch{}},900);
  }catch(e){setError(String(e));}finally{setActiveAllBusy(false)}
 };
 const syncProviderDraft=(snap:ProviderSnapshot)=>{
  const next={} as Record<ProviderRole,Record<ProviderSlot,ProviderDraftSlot>>;
  for(const [r] of PROVIDER_ROLES){
   next[r]={} as Record<ProviderSlot,ProviderDraftSlot>;
   for(const [s] of PROVIDER_SLOTS){
    const cur=snap.roles?.[r]?.[s];
    next[r][s]={endpoint:cur?.endpoint??"",model:cur?.model??"",api_key:cur?.api_key_set?SECRET_MASK:""};
   }
  }
  setProviderDraft(next);
 };
 const sendTestTelegram=async()=>{
  if(!owner||tgTestBusy)return;
  setTgTestBusy(true);setError("");setMessage("");
  try{
   const res=await readJSON<{ok:boolean;result:{delivered:boolean;status:string;message_id?:number|null;error_code?:string|null}}>("/api/owner/telegram-test",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({chat_id:botChatId.trim()||undefined,bot_token:botToken.trim()||undefined}),
   });
   if(res.result.delivered)setMessage(`Đã gửi tin thử thành công (message_id=${res.result.message_id??"—"}) · chưa tự lưu`);
   else setError(`Gửi tin thử thất bại: ${res.result.status}${res.result.error_code?" · "+res.result.error_code:""}`);
  }catch(e){setError(String(e));}finally{setTgTestBusy(false)}
 };
 const saveTelegramBot=async()=>{
  if(!owner||botBusy||busy)return;
  setBotBusy(true);setError("");setMessage("");setBotNotice("");
  try{
   const res=await readJSON<{ok:boolean;result:BotSettingsSnapshot}>("/api/owner/telegram-bot",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({chat_id:botChatId.trim(),bot_token:botToken.trim()}),
   });
   setBotSaved(res.result);setBotChatId(res.result.chat_id);setBotToken(res.result.bot_token_set?SECRET_MASK:"");
   setBotNotice(`Đã lưu Telegram Bot · ${res.result.worker_applied?"Worker đã áp dụng":"Worker chưa xác nhận áp dụng"}`);
   await reload();
  }catch(e){setError(String(e));}finally{setBotBusy(false)}
 };
 const cancelTelegramBot=()=>{
  if(botSaved){setBotChatId(botSaved.chat_id);setBotToken(botSaved.bot_token_set?SECRET_MASK:"");}
  else{setBotChatId("");setBotToken("");}
  setBotNotice("Đã hủy bản nháp Telegram Bot.");
 };
 const testProviderSlot=async(role:ProviderRole,slot:ProviderSlot)=>{
  const k=`${role}:${slot}`,slotDraft=providerDraft[role][slot];
  if(!owner||providerTestingKey||providerBusy)return;
  setProviderTestingKey(k);setError("");setMessage("");
  try{
   const res=await readJSON<{ok:boolean;result:{ok:boolean;status:string;error_code?:string|null;model:string}}>("/api/owner/providers/test",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({role,slot,endpoint:slotDraft.endpoint,model:slotDraft.model,api_key:slotDraft.api_key}),
   });
   const r=res.result;
   setProviderTests(prev=>({...prev,[k]:{ok:r.ok,label:r.ok?`PASS (${r.model})`:`FAIL: ${r.status}${r.error_code?" · "+r.error_code:""}`}}));
  }catch(e){setProviderTests(prev=>({...prev,[k]:{ok:false,label:`FAIL: ${String(e)}`}}));}
  finally{setProviderTestingKey(null)}
 };
 const saveProviders=async()=>{
  if(!owner||providerBusy||busy)return;
  setProviderBusy(true);setError("");setMessage("");setProviderNotice("");
  try{
   const res=await readJSON<{ok:boolean;result:ProviderSnapshot}>("/api/owner/providers",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({roles:providerDraft}),
   });
   setProviderSaved(res.result);syncProviderDraft(res.result);
   setProviderNotice(`Đã lưu cấu hình Provider · ${res.result.worker_applied?"Worker đã áp dụng":"Worker chưa xác nhận áp dụng"}`);
  }catch(e){setError(String(e));}finally{setProviderBusy(false)}
 };
 const loginBroker=async()=>{
  if(liveArmed){setDisarmNotice("Đăng nhập MT5");return;}
  if(!owner||busy||mt5LoginBusy)return;
  setMt5LoginBusy(true);setError("");setMessage("");
  try{
   const res=await readJSON<{ok:boolean;result:MT5Preview&{logged_in?:boolean}}>("/api/owner/mt5-login",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({server:mt5Server.trim(),login:mt5Login.trim(),password:mt5Password}),
   });
   setMt5Password("");
   setPreview(res.result);
   setMessage(`Đã đăng nhập MT5 · Account ${res.result.identity.login} · ${res.result.identity.server}`);
  }catch(e){setError(String(e));}finally{setMt5LoginBusy(false)}
 };
 const cancelProviders=()=>{
  if(providerSaved)syncProviderDraft(providerSaved);
  setProviderTests({});setProviderNotice("Đã hủy thay đổi Provider.");
 };
 const reload=useCallback(async()=>{
  if(!owner)return;
  const fresh=await readJSON<SetupSnapshot>("/api/owner/setup");
  setSnapshot(fresh);
 },[owner]);
 useEffect(()=>{void refreshServices();},[refreshServices]);
 useEffect(()=>{let alive=true;if(owner){
  void readJSON<SetupSnapshot>("/api/owner/setup").then(data=>{if(alive)setSnapshot(data);}).catch(e=>{if(alive)setError(String(e));});
  void readJSON<ExecutionSwitchStatus>("/api/owner/execution-switch").then(data=>{if(alive)setExecSwitch(data);}).catch(()=>{if(alive)setExecSwitch(null);});
  void readJSON<ProviderSnapshot>("/api/owner/providers").then(data=>{if(alive){setProviderSaved(data);syncProviderDraft(data);}}).catch(()=>{});
  void readJSON<BotSettingsSnapshot>("/api/owner/telegram-bot").then(data=>{if(alive){setBotSaved(data);setBotChatId(data.chat_id);setBotToken(data.bot_token_set?SECRET_MASK:"");}}).catch(()=>{});
 }return()=>{alive=false};},[owner]);
 useEffect(()=>{
  const data=snapshot?.sections?.[section];
  if(section==="level"){
   setLevelDraft(data&&Array.isArray(data.fields.bands)?makeLevelDraft(data.fields.bands):[]);
   setDraft({});
  }else{
   setDraft(data?Object.fromEntries(Object.entries(data.fields).map(([key,value])=>
    [key,typeof value==="boolean"?value:value==null?"":String(value)])):{});
  }
 },[snapshot,section]);
 const save=async()=>{
  if(liveArmed){setDisarmNotice("Lưu cấu hình cài đặt");return;}
  const data=snapshot?.sections[section];
  if(!owner||!data?.revision||busy)return;
  setBusy(true);setError("");setMessage("");
  try{
   const changes=section==="level"
    ? JSON.stringify(serializeLevelDraft(levelDraft))===JSON.stringify(data.fields.bands)?{}
      :{bands:serializeLevelDraft(levelDraft)}
    :Object.fromEntries(Object.entries(draft).filter(([key,value])=>
       String(value)!==String(data.fields[key]??"")).map(([key,value])=>[key,normalize(key,value)]));
   if(Object.keys(changes).length===0){setMessage("No changes");return;}
   const response=await readJSON<{ok:boolean;result:{status:string;requires_restart?:string[]}}>("/api/owner/settings",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({section,expected_revision:data.revision,changes}),
   });
   setMessage((response.result.requires_restart??[]).length?"Saved · Reload required":"Settings saved");
   await reload();
  }catch(e){setError(String(e));}finally{setBusy(false)}
 };
 const saveBooleanField=async(key:string,nextValue:boolean)=>{
  if(liveArmed){setDisarmNotice(`Đổi trạng thái ${fieldLabel(key)}`);return;}
  const data=snapshot?.sections[section];
  if(!owner||!data?.revision||busy)return;
  const prevValue=draft[key];
  setDraft(prev=>({...prev,[key]:nextValue}));
  setBusy(true);setError("");setMessage("");
  try{
   const response=await readJSON<{ok:boolean;result:{status:string;requires_restart?:string[]}}>("/api/owner/settings",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({section,expected_revision:data.revision,changes:{[key]:nextValue}}),
   });
   setMessage((response.result.requires_restart??[]).length?`${fieldLabel(key)}: ${nextValue?"ON":"OFF"} · Đã lưu (Reload required)`:`${fieldLabel(key)}: ${nextValue?"ON":"OFF"} · Đã lưu`);
   await reload();
  }catch(e){
   setDraft(prev=>({...prev,[key]:prevValue}));
   setError(String(e));
  }finally{setBusy(false)}
 };
 const checkBroker=async()=>{
  setBusy(true);setError("");setPreview(null);setShowBindConfirm(false);setMessage("");
  try{setPreview(await readJSON<MT5Preview>("/api/owner/mt5-preview"));}
  catch(e){setError(String(e));}finally{setBusy(false)}
 };
 const setExecution=async(enabled:boolean)=>{
  if(!owner||execBusy||busy)return;
  setExecBusy(true);setError("");setMessage("");
  try{
   const data=await readJSON<{ok:boolean;result:{enabled:boolean;source:string;warnings?:string[]}}>(
    "/api/owner/execution-switch",{method:"POST",
     headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
     body:JSON.stringify({enabled,confirmation:enabled?"ENABLE-EXECUTION":"DISABLE-EXECUTION"})});
   setExecSwitch(old=>old?{...old,enabled:data.result.enabled,source:data.result.source,warnings:data.result.warnings??[]}:old);
   setMessage((enabled?"EXECUTION ENABLED":"EXECUTION DISABLED")+" · "+data.result.source+" · applies at next worker check");
  }catch(e){setError(String(e));}finally{setExecBusy(false)}
 };
 const bindBroker=async()=>{
  if(!preview||!showBindConfirm||busy||!owner||liveArmed)return;
  setBusy(true);setError("");setMessage("");
  try{
   const data=await readJSON<{ok:boolean;result:{status:string;v0:string;currency:string}}>("/api/owner/mt5-bind",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({expected_fingerprint:preview.fingerprint,confirmation:"BIND ACCOUNT"}),
   });
   setMessage(data.result.status+" · V0 "+data.result.v0+" "+data.result.currency+" · Trading remains DISARMED");
   setPreview(null);setShowBindConfirm(false);
   await reload();
  }catch(e){setError(String(e));}finally{setBusy(false)}
 };
 const switchBroker=async()=>{
  if(!preview||!showSwitchConfirm||busy||!owner||liveArmed)return;
  setBusy(true);setError("");setMessage("");
  try{
   const data=await readJSON<{ok:boolean;result:{status:string;v0:string;currency:string;restore_failed_units?:string[]}}>("/api/owner/mt5-switch",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({expected_fingerprint:preview.fingerprint,confirmation:"SWITCH ACCOUNT",...(switchRequestId?{request_id:switchRequestId}:{}),...(Object.keys(switchMapping).length?{symbol_mapping:switchMapping}:{})}),
   });
   const failedUnits=data.result.restore_failed_units??[];
   if(failedUnits.length>0){
    setError(`Đã đổi tài khoản (V0 ${data.result.v0} ${data.result.currency}, DISARMED) nhưng các unit chưa khởi động lại được: ${failedUnits.join(", ")}`);
   }else{
    setMessage(data.result.status+" · V0 "+data.result.v0+" "+data.result.currency+" · Journal mới · DISARMED");
   }
   setPreview(null);setShowSwitchConfirm(false);setSwitchRequestId("");setSwitchMapping({});
   await reload();
  }catch(e){setError(String(e));}finally{setBusy(false)}
 };
 const toggleAlgoTrading=async(enabled:boolean)=>{
  if(!preview||busy||algoBusy||!owner)return;
  setAlgoBusy(true);setError("");setMessage("");
  try{
   const data=await readJSON<{ok:boolean;result:{algo_trading:boolean;changed:boolean}}>("/api/owner/mt5-algo-trading",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({enabled}),
   });
   setPreview(old=>old?{...old,algo_trading:data.result.algo_trading}:old);
   setMessage(`Algo Trading: ${data.result.algo_trading?"ON":"OFF"}${data.result.changed?" (đã cập nhật MT5)":" (đang giữ nguyên)"}`);
  }catch(e){setError(String(e));}finally{setAlgoBusy(false)}
 };
 if(!owner)return <div style={muted}>Owner authentication required for First-Run Setup and Settings.</div>;
 const active=snapshot?.sections?.[section];
 const statusItems:Array<["core"|"journal"|"broker"|"trading",string,string|undefined]>=[
  ["core","CORE",snapshot?.readiness.core_config],["journal","JOURNAL",snapshot?.readiness.journal],
  ["broker","BROKER",snapshot?.readiness.broker],["trading","TRADING",snapshot?.readiness.trading],
 ];
 return <div className="lc-setup-root" style={{color:"#d8e9f2"}} role="region" aria-label="First-run setup and settings">
  <div className="lc-setup-tabs lc-setup-worktabs" role="tablist" aria-label="First Run and Settings navigation" onKeyDown={e=>{if(e.key==="ArrowRight"||e.key==="ArrowLeft"){e.preventDefault();setWorkTab(t=>t==="trading"?"infra":"trading");}}}>
   <button type="button" role="tab" aria-selected={workTab==="trading"} onClick={()=>setWorkTab("trading")}>Cài đặt giao dịch &amp; thông báo</button>
   <button type="button" role="tab" aria-selected={workTab==="infra"} onClick={()=>setWorkTab("infra")}>Hạ tầng &amp; vận hành</button>
  </div>
  {workTab==="infra"&&<>
  <section style={surface} className="lc-setup-status">
   <strong className="lc-setup-section-title">SYSTEM STATUS</strong>
   <div className="lc-setup-status-row">
    {statusItems.map(([key,label,value])=>
      <div className="lc-setup-status-chip" key={key} title={value??"Loading"}>
       <span>{label}</span><b>{briefState(key,value)}</b>
      </div>)}
   </div>
  </section>
  <section style={surface} className="lc-setup-services">
   <details>
    <summary>
     <strong className="lc-setup-section-title">SERVICE HEALTH</strong>
     <span className="lc-setup-service-total">{services?.services
      ? services.services.filter(item=>item.status==="active"||item.status==="waiting").length+"/"+services.services.length+" active"
      : "Unavailable"}</span>
    </summary>
    <div className="lc-setup-service-body">
     <div className="lc-setup-service-toolbar">
      <button type="button" onClick={()=>void refreshServices()}>Refresh</button>
      {owner&&<button type="button" className="lc-provider-save-btn" disabled={activeAllBusy||svcBusy!==null} onClick={()=>setShowActiveAllConfirm(true)}>{activeAllBusy?"Đang kích hoạt…":"Active all"}</button>}
     </div>
     {services?.services?.length
      ? <div className="lc-setup-service-grid">{services.services.map(item=>{
         const badgeCls=item.status==="active"?"is-active":item.status==="waiting"?"is-waiting":"is-failed";
         return <div key={item.unit} className="lc-setup-service-row" title={item.unit}>
          <div className="lc-setup-service-info">
           <span className="lc-setup-service-name">{item.name}</span>
           <b className={`lc-setup-service-badge ${badgeCls}`}>{item.status==="waiting"&&item.next_elapse?`Đang chờ · ${item.next_elapse}`:item.status}</b>
          </div>
          {owner&&item.kind==="daemon"&&<div className="lc-setup-service-actions">
           <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc({service:item,action:"start"})}>Khởi động</button>
           <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc({service:item,action:"stop"})}>Dừng</button>
           <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc({service:item,action:"restart"})}>Khởi động lại</button>
          </div>}
          {owner&&item.kind==="timer"&&<div className="lc-setup-service-actions">
           <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc({service:item,action:"run_once"})}>Chạy ngay</button>
           <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc({service:item,action:item.timer_active==="active"?"pause_timer":"resume_timer"})}>{item.timer_active==="active"?"Tạm dừng lịch":"Tiếp tục lịch"}</button>
          </div>}
         </div>;
        })}</div>
      : <p role="status">Service telemetry unavailable</p>}
    </div>
   </details>
  </section>
  <section style={surface} className="lc-setup-broker">
   <div className="lc-setup-heading"><strong className="lc-setup-section-title">MT5 ACCOUNT</strong>
    <button type="button" disabled={busy||mt5LoginBusy} onClick={()=>void checkBroker()}>CHECK MT5 ACCOUNT</button></div>
   <div className="lc-mt5-login-form">
    <div className="lc-tg-inputs">
     <label className="lc-tg-field">
      <span>MT5 Server</span>
      <input type="text" aria-label="MT5 Server" placeholder="Exness-MT5Trial14" value={mt5Server} disabled={busy||mt5LoginBusy} onChange={e=>setMt5Server(e.target.value)} autoComplete="off" spellCheck={false}/>
     </label>
     <label className="lc-tg-field">
      <span>Account ID</span>
      <input type="text" aria-label="MT5 Account ID" placeholder="416681418" value={mt5Login} disabled={busy||mt5LoginBusy} onChange={e=>setMt5Login(e.target.value)} autoComplete="off" spellCheck={false}/>
     </label>
     <label className="lc-tg-field">
      <span>Password</span>
      <input type="password" aria-label="MT5 Password" placeholder="MT5 Password" value={mt5Password} disabled={busy||mt5LoginBusy} onChange={e=>setMt5Password(e.target.value)} autoComplete="new-password" spellCheck={false}/>
     </label>
    </div>
    <div className="lc-tg-actions">
     <button type="button" className="lc-provider-save-btn" disabled={busy||mt5LoginBusy||!mt5Server.trim()||!mt5Login.trim()||!mt5Password} onClick={()=>void loginBroker()}>{mt5LoginBusy?"Đang đăng nhập…":"Đăng nhập MT5"}</button>
    </div>
   </div>
   {preview&&<div className="lc-setup-broker-preview">
    <span>Account <b>{preview.identity.login}</b> · {preview.identity.server} · {preview.identity.currency}
     {' · '}Equity <b>{preview.equity}</b>
     {preview.algo_trading!=null&&<> · <b className={`lc-algo-badge ${preview.algo_trading?"is-on":"is-off"}`}>Algo Trading: {preview.algo_trading?"ON":"OFF"}</b></>}</span>
    {preview.algo_trading!=null&&<button type="button" className="lc-setup-bind-trigger" disabled={busy||algoBusy}
     onClick={()=>void toggleAlgoTrading(!preview.algo_trading)}>{algoBusy?"Đang chuyển…":preview.algo_trading?"TẮT ALGO TRADING":"BẬT ALGO TRADING"}</button>}
    <button ref={bindTriggerRef} type="button" className="lc-setup-bind-trigger" disabled={busy}
     onClick={()=>{if(liveArmed){setDisarmNotice("BIND ACCOUNT");return;}setError("");setShowSwitchConfirm(false);setShowBindConfirm(true);}}>BIND ACCOUNT</button>
    <button type="button" className="lc-setup-bind-trigger" disabled={busy}
     onClick={()=>{
      if(liveArmed){setDisarmNotice("SWITCH ACCOUNT");return;}
      setError("");setShowBindConfirm(false);
      setSwitchRequestId(`sw_${Date.now()}_${Math.random().toString(36).slice(2,10)}`);
      const initMap:Record<string,string>={};
      for(const [base,opts] of Object.entries(preview.symbol_candidates??{})){if(opts.length>0)initMap[base]=opts[0];}
      setSwitchMapping(initMap);
      setShowSwitchConfirm(true);
     }}>SWITCH ACCOUNT</button>
   </div>}
  </section>
  <section style={surface} className="lc-setup-execution">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title">ENTRY EXECUTION</strong>
    <span className="lc-setup-service-total">{execSwitch?(execSwitch.enabled?"ENABLED":"DISABLED")+" · "+execSwitch.source:"Unavailable"}</span>
   </div>
   {execSwitch?<>
    <p role="status">Override {execSwitch.override_present?(execSwitch.override_valid?"present":"INVALID"):"absent"} · Installer env {execSwitch.env_present?"present":"absent"} · YAML {execSwitch.config_enabled===null?"invalid":execSwitch.config_enabled?"true":"false"}</p>
    {execSwitch.warnings.length>0&&<p role="alert">{execSwitch.warnings.join(" · ")}</p>}
    <label className="lc-setup-toggle">
     <input type="checkbox" role="switch" aria-label="Enable execution switch"
      checked={execSwitch.enabled} disabled={busy||execBusy}
      onChange={event=>void setExecution(event.target.checked)}/>
     <span className="lc-setup-toggle-track" aria-hidden="true"><span className="lc-setup-toggle-thumb"/></span>
     <span className="lc-setup-toggle-state">{execSwitch.enabled?"ENABLED":"DISABLED"}</span>
    </label>
    <p className="lc-certification-scope-note">Owner override only. ARM, account binding, certificate, strategy mode and fresh dispatch gates still apply.</p>
   </>:<p role="status">Execution switch unavailable</p>}
  </section>
  </>}
  {workTab==="trading"&&<>
  <section style={surface} className="lc-setup-settings">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title">SETTINGS</strong>
   </div>
   {liveArmed&&<p role="status" className="lc-setup-locked">ARMED · EDITING LOCKED</p>}
   <div className="lc-setup-tabs">
    {KEYS.map(key=><button key={key} type="button" aria-pressed={section===key} onClick={()=>{setSection(key);setError("");setMessage("");}}>{SECTION_LABELS[key]}</button>)}
   </div>
    <div role="group" aria-label={SECTION_LABELS[section]} className="lc-setup-fields">
     {section==="decision" ? null :
      section==="level"&&active?.status==="AVAILABLE" ?
      <LevelBandsEditor draft={levelDraft} onChange={setLevelDraft} disabled={busy||liveArmed}/> :
      active?.status==="AVAILABLE" ? Object.entries(active.fields)
       .filter(([key])=>section!=="risk"||RISK_MONITOR_KEYS.has(key))
       .map(([key,value])=>{
       const meta=FIELD_PRESENTATION[key],id="setup-"+section+"-"+key.replace(/\./g,"-");
       const help=meta?.help??active.descriptions?.[key]??"";
       const numeric=INT_KEYS.has(key)||DECIMAL_KEYS.has(key);
       return <div key={key} className="lc-setup-setting">
        <div className="lc-setup-setting-name">
         <label className="lc-setup-field-label" htmlFor={id}>{fieldLabel(key)}</label>
        </div>
        {help&&<span id={id+"-help"} className="lc-setup-sr-only">{help}</span>}
        {typeof value==="boolean"?
         <label className="lc-setup-toggle lc-setup-field-toggle" htmlFor={id}>
          <input id={id} type="checkbox" checked={draft[key]===true} disabled={busy}
           aria-describedby={help?id+"-help":undefined}
           onChange={e=>void saveBooleanField(key,e.target.checked)}/>
          <span className="lc-setup-toggle-track" aria-hidden="true"><span className="lc-setup-toggle-thumb"/></span>
          <span className="lc-setup-toggle-state">{draft[key]===true?"ON":"OFF"}</span>
         </label>:
         <div className={`lc-setup-value-wrap${numeric?" is-numeric":""}`}>
          <input id={id} type={numeric?"number":"text"}
           inputMode={INT_KEYS.has(key)?"numeric":DECIMAL_KEYS.has(key)?"decimal":undefined}
           min={numeric?"0":undefined} step={INT_KEYS.has(key)?"1":DECIMAL_KEYS.has(key)?"any":undefined}
           value={String(draft[key]??"")} disabled={busy||liveArmed}
           aria-describedby={help?id+"-help":undefined}
           onChange={e=>setDraft(prev=>({...prev,[key]:e.target.value}))} autoComplete="off" spellCheck={false}/>
          {meta?.unit&&<span className="lc-setup-unit" aria-hidden="true">{meta.unit}</span>}
         </div>}
       </div>;
      }):<p style={muted}>{active?.status??"Loading configuration..."}</p>}
    </div>
    {section!=="decision"&&<button type="button" style={{marginTop:"12px"}} disabled={!active?.revision||busy} onClick={()=>void save()}>SAVE CHANGES</button>}
  </section>
  {section==="decision"&&<section style={surface} className="lc-setup-settings" aria-label="Cấu hình Model và Fallback Provider">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title">MODEL &amp; FALLBACK PROVIDERS</strong>
    <span style={muted}>{providerSaved?.saved_at_utc?`Đã lưu · ${providerSaved.worker_applied?"Worker đã áp dụng":"Worker chưa áp dụng"}`:"Chưa có cấu hình provider"}</span>
   </div>
   <div className="lc-provider-groups">
    {PROVIDER_ROLES.map(([role,roleTitle])=>{
     const collapsed=collapsedRoles[role];
     return <div key={role} className="lc-provider-card">
      <div className="lc-provider-card-head">
       <div className="lc-provider-card-title-wrap">
        <button type="button" className="lc-provider-collapse-btn" aria-expanded={!collapsed}
         aria-label={`${collapsed?"Mở rộng":"Thu gọn"} ${roleTitle}`}
         onClick={()=>setCollapsedRoles(prev=>({...prev,[role]:!prev[role]}))}>
         {collapsed?"▸":"▾"}
        </button>
        <strong className="lc-provider-role-title">{roleTitle}</strong>
       </div>
       <span className="lc-provider-role-sub">Primary + 2 Fallbacks</span>
      </div>
      {!collapsed&&<>
       <div className="lc-provider-col-head" aria-hidden="true">
        <span>SLOT</span><span>ENDPOINT URL</span><span>MODEL</span><span>API KEY</span><span>ACTION</span>
       </div>
       {PROVIDER_SLOTS.map(([slot,slotTitle])=>{
        const k=`${role}:${slot}`,val=providerDraft[role][slot],t=providerTests[k];
        const updateSlot=(patch:Partial<ProviderDraftSlot>)=>{
         setProviderDraft(prev=>({...prev,[role]:{...prev[role],[slot]:{...prev[role][slot],...patch}}}));
         setProviderTests(prev=>{const cp={...prev};delete cp[k];return cp;});
        };
        return <div key={k} className="lc-provider-slot">
         <div className="lc-provider-slot-grid">
          <span className="lc-provider-slot-label">{slotTitle}</span>
          <input type="url" aria-label={`Provider ${role} ${slot} Endpoint`} placeholder="https://..." value={val.endpoint} disabled={providerBusy} onChange={e=>updateSlot({endpoint:e.target.value})} autoComplete="off" spellCheck={false}/>
          <input type="text" aria-label={`Provider ${role} ${slot} Model`} placeholder="Tên model" value={val.model} disabled={providerBusy} onChange={e=>updateSlot({model:e.target.value})} autoComplete="off" spellCheck={false}/>
          <input type="password" aria-label={`Provider ${role} ${slot} API Key`} placeholder={providerSaved?.roles?.[role]?.[slot]?.api_key_set?SECRET_MASK:"API Key"} value={val.api_key} disabled={providerBusy} onChange={e=>updateSlot({api_key:e.target.value})} autoComplete="new-password" spellCheck={false}/>
          <button type="button" className="lc-provider-test-btn" disabled={providerTestingKey!==null||providerBusy||!val.endpoint||!val.model} onClick={()=>void testProviderSlot(role,slot)}>{providerTestingKey===k?"Đang thử…":"Test API Provider"}</button>
         </div>
         {t&&<div className={`lc-provider-result ${t.ok?"is-pass":"is-fail"}`}>{slotTitle}: {t.label}</div>}
        </div>;
       })}
      </>}
     </div>;
    })}
   </div>
   <div className="lc-provider-actions">
    <button type="button" className="lc-provider-save-btn" disabled={providerBusy||busy} onClick={()=>void saveProviders()}>{providerBusy?"Đang lưu…":"SAVE"}</button>
    <button type="button" disabled={providerBusy||busy} onClick={cancelProviders}>Hủy</button>
   </div>
   {providerNotice&&<p role="status" style={{color:"#8de0c1",fontSize:"11px",marginTop:"6px"}}>{providerNotice}</p>}
  </section>}
  {section==="notifications"&&<>
  <section style={surface} className="lc-setup-settings lc-tg-card" aria-label="Cấu hình Telegram Bot trực tiếp">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title" title="Telegram Bot API token is stored in protected telegram.env; never returned to browser.">TELEGRAM BOT API</strong>
    <div className="lc-tg-status">
     <span>BOT TOKEN <b>{snapshot?.secrets.bot_token_set?"✓":"—"}</b></span>
     <span>CHAT ID <b>{snapshot?.secrets.bot_chat_id_set?"✓":"—"}</b></span>
    </div>
   </div>
   <div className="lc-tg-inputs">
    <label className="lc-tg-field">
     <span>User ID / Chat ID</span>
     <input type="text" aria-label="Telegram User ID / Chat ID" placeholder="User ID / Chat ID" value={botChatId} disabled={botBusy} onChange={e=>setBotChatId(e.target.value)} autoComplete="off" spellCheck={false}/>
    </label>
    <label className="lc-tg-field">
     <span>Bot Token</span>
     <input type="password" aria-label="Telegram Bot Token" placeholder={botSaved?.bot_token_set?SECRET_MASK:"Bot Token"} value={botToken} disabled={botBusy} onChange={e=>setBotToken(e.target.value)} autoComplete="new-password" spellCheck={false}/>
    </label>
   </div>
   <div className="lc-tg-actions">
    <button type="button" disabled={tgTestBusy||botBusy||busy} onClick={()=>void sendTestTelegram()}>{tgTestBusy?"Đang gửi…":"Gửi tin thử"}</button>
    <button type="button" className="lc-tg-save-btn" disabled={botBusy||busy||!botChatId.trim()} onClick={()=>void saveTelegramBot()}>{botBusy?"Đang lưu…":"Lưu Telegram Bot"}</button>
    <button type="button" disabled={botBusy||busy} onClick={cancelTelegramBot}>Hủy</button>
   </div>
   {botNotice&&<p role="status" style={{color:"#8de0c1",fontSize:"11px",marginTop:"6px"}}>{botNotice}</p>}
  </section>
  <section style={surface} className="lc-setup-telethon">
   <strong className="lc-setup-section-title" title="Telethon sign-in is configured locally using scripts/setup_telethon.py. No credentials are accepted by the browser.">TELETHON SESSION</strong>
   <span>API ID <b>{snapshot?.secrets.api_id_set?"✓":"—"}</b></span>
   <span>API HASH <b>{snapshot?.secrets.api_hash_set?"✓":"—"}</b></span>
   <span>SESSION <b title="Presence does not prove authorization">{snapshot?.secrets.session_present?"FILE PRESENT":"MISSING"}</b></span>
  </section>
  </>}
  </>}
  {pendingSvc&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Xác nhận thao tác dịch vụ">
    <div className="lc-setup-confirm-eyebrow">SERVICE CONTROL</div>
    <h2>{pendingSvc.service.name} · {pendingSvc.action}</h2>
    <p>{pendingSvc.service.impact_note||"Thao tác chỉ áp dụng lên unit được chọn, không đổi ARM/KILL."}</p>
    {liveArmed&&pendingSvc.service.executor_sensitive&&<p role="alert" style={{color:"#ff9f9f"}}>Cảnh báo: hệ thống đang ARM — khởi động/restart executor có thể xử lý lệnh đang chờ.</p>}
    {pendingSvc.service.self_disruptive&&(pendingSvc.action==="stop"||pendingSvc.action==="restart")&&<p role="alert" style={{color:"#ff9f9f"}}>Cảnh báo ngắt kết nối: thao tác này dừng/khởi động lại dịch vụ phục vụ chính giao diện này. Nếu chọn Dừng (stop), bạn cần SSH vào máy chủ để bật lại.</p>}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc(null)}>Hủy</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={svcBusy!==null} onClick={()=>void runServiceAction(pendingSvc.service.unit,pendingSvc.action)}>{svcBusy?"Đang xử lý…":"Xác nhận"}</button>
    </div>
   </section>
  </div>}
  {showSwitchConfirm&&preview&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Confirm MT5 account switch">
    <div className="lc-setup-confirm-eyebrow">ACCOUNT SWITCH</div>
    <h2>Chuyển sang tài khoản MT5 mới</h2>
    <p>Sao lưu journal cũ, tạo DB mới và liên kết tài khoản mới (giữ DISARM). Lịch sử cũ sẽ không còn trên dashboard.</p>
    <dl className="lc-setup-account-summary">
     <div className="lc-setup-account-span"><dt>TÀI KHOẢN CŨ → MỚI</dt><dd>{preview.current_bound_fingerprint?`${preview.current_bound_fingerprint.slice(0,12)}…`:"Chưa liên kết"} → {preview.fingerprint.slice(0,12)}…</dd></div>
     <div><dt>ACCOUNT MỚI</dt><dd>{preview.identity.login}</dd></div>
     <div><dt>SERVER</dt><dd>{preview.identity.server}</dd></div>
     <div><dt>CURRENCY</dt><dd>{preview.identity.currency}</dd></div>
     <div><dt>EQUITY</dt><dd>{preview.equity} {preview.identity.currency}</dd></div>
    </dl>
    {Object.entries(preview.symbol_candidates??{}).some(([,opts])=>opts.length>0)&&<div className="lc-setup-symbol-map">
     <div className="lc-setup-symbol-map-title">HỢP ĐỒNG BROKER</div>
     <div className="lc-setup-symbol-map-grid">
      {Object.entries(preview.symbol_candidates??{}).filter(([,opts])=>opts.length>0).map(([base,opts])=>
       <label key={base} className="lc-setup-symbol-row">
        <span>HỢP ĐỒNG {base}</span>
        <select aria-label={`Chọn mã broker cho ${base}`} value={switchMapping[base]??opts[0]} onChange={e=>setSwitchMapping(m=>({...m,[base]:e.target.value}))}>
         {opts.map(opt=><option key={opt} value={opt}>{opt}</option>)}
        </select>
       </label>)}
     </div>
    </div>}
    {error&&<p role="alert" className="lc-setup-confirm-error">{error}</p>}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={busy} onClick={()=>{setShowSwitchConfirm(false);setSwitchRequestId("");setSwitchMapping({});}}>Hủy</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={busy||liveArmed} onClick={()=>void switchBroker()}>{busy?"Đang chuyển…":"Xác nhận SWITCH ACCOUNT"}</button>
    </div>
   </section>
  </div>}
  {showBindConfirm&&preview&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section ref={bindDialogRef} className="lc-setup-confirm-box" role="alertdialog" aria-modal="true"
    aria-labelledby="lc-bind-title" aria-describedby="lc-bind-description">
    <div className="lc-setup-confirm-eyebrow">ACCOUNT SECURITY</div>
    <h2 id="lc-bind-title">Confirm MT5 account binding</h2>
    <p id="lc-bind-description">Confirm this account to anchor Level 0. Trading remains unchanged.</p>
    <dl className="lc-setup-account-summary">
     <div><dt>ACCOUNT</dt><dd>{preview.identity.login}</dd></div>
     <div><dt>SERVER</dt><dd>{preview.identity.server}</dd></div>
     <div><dt>CURRENCY</dt><dd>{preview.identity.currency}</dd></div>
     <div><dt>CURRENT EQUITY</dt><dd>{preview.equity} {preview.identity.currency}</dd></div>
    </dl>
    {error&&<p role="alert" className="lc-setup-confirm-error">{error}</p>}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={busy} onClick={()=>setShowBindConfirm(false)}>Cancel</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={busy||liveArmed}
      onClick={()=>void bindBroker()}>{busy?"Binding…":"Confirm Bind & Anchor Level 0"}</button>
    </div>
   </section>
  </div>}
  {showActiveAllConfirm&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Xác nhận Active all">
    <div className="lc-setup-confirm-eyebrow">SERVICE HEALTH · ACTIVE ALL</div>
    <h2>Khởi động lại toàn bộ dịch vụ &amp; timer</h2>
    <p>Hệ thống sẽ bật/khởi động lại toàn bộ service nền và timer FX-AI, sau đó tự tải lại giao diện dashboard.</p>
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={activeAllBusy} onClick={()=>setShowActiveAllConfirm(false)}>Hủy</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={activeAllBusy} onClick={()=>void runActiveAll()}>{activeAllBusy?"Đang kích hoạt…":"Xác nhận Active all"}</button>
    </div>
   </section>
  </div>}
  {disarmNotice&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Yêu cầu DISARM">
    <div className="lc-setup-confirm-eyebrow">YÊU CẦU AN TOÀN</div>
    <h2>Cần DISARM hệ thống trước</h2>
    <p>Thao tác <b>{disarmNotice}</b> chỉ thực hiện được khi hệ thống đang ở trạng thái <b>DISARM</b>. Vui lòng bấm <b>DISARM</b> trên thanh điều khiển chính rồi thử lại.</p>
    <div className="lc-setup-confirm-actions">
     <button type="button" className="lc-setup-confirm-submit" onClick={()=>setDisarmNotice(null)}>Đã hiểu</button>
    </div>
   </section>
  </div>}
  {error&&!showBindConfirm&&<p role="alert" style={{color:"#ff9f9f",fontSize:"12px"}}>{error}</p>}
  {message&&<p role="status" style={{color:"#8de0c1",fontSize:"12px"}}>{message}</p>}
 </div>;
}
