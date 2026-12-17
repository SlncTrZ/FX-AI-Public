import {useCallback,useEffect,useRef,useState} from "react";
import "./setup-console.css";
import {releaseHeaders} from "./release";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {LevelBandsEditor,makeLevelDraft,serializeLevelDraft} from "./LevelBandsEditor";
import type {LevelBand,LevelBandDraft} from "./LevelBandsEditor";
import {beginSwitchOperation,completeSwitchOperation,normalizeSwitchMapping,readPendingSwitch} from "./switch-operation";
import type {PendingSwitch} from "./switch-operation";
import {useDialogFocus} from "./dialog-focus";
import {StewardPanel} from "./StrategyControls";

type WorkTab="trading"|"infra"|"steward";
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
type ProviderRuntimeScope="RUNTIME_CONSUMED"|"SAVED_TEST_ONLY";
type ProviderSlotState={endpoint:string;model:string;api_key_set:boolean;api_key_display:string;
 runtime_scope?:ProviderRuntimeScope;runtime_consumer?:string|null};
type ProviderDraftSlot={endpoint:string;model:string;api_key:string};
type ProviderSnapshot={
 saved_at_utc:string|null;worker_applied:boolean;worker_applied_note:string;
 roles:Record<ProviderRole,Record<ProviderSlot,ProviderSlotState>>;
};
function providerRoleUsage(snapshot:ProviderSnapshot|null,role:ProviderRole){
 const runtime=PROVIDER_SLOTS.filter(([slot])=>snapshot?.roles?.[role]?.[slot]?.runtime_scope==="RUNTIME_CONSUMED").map(([,title])=>title);
 const savedOnly=PROVIDER_SLOTS.filter(([slot])=>snapshot?.roles?.[role]?.[slot]?.runtime_scope==="SAVED_TEST_ONLY").map(([,title])=>title);
 if(runtime.length===PROVIDER_SLOTS.length)return {label:"Runtime đọc: cả 3 slot",kind:"runtime"};
 if(savedOnly.length===PROVIDER_SLOTS.length)return {label:"Chỉ lưu & test — không có runtime consumer",kind:"saved-only"};
 if(runtime.length||savedOnly.length)return {label:`Runtime đọc: ${runtime.join(", ")} · Chỉ lưu & test: ${savedOnly.join(", ")}`,kind:"mixed"};
 return {label:"",kind:"unknown"};
}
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
type SetupError={cause:unknown;fallback:string};
type SaveReadback={section:SectionKey;status:string;requiresRestart:string[];readback:"pending"|"confirmed"|"failed"};
type ProviderTest={ok:true;label:string}|{ok:false;error:SetupError};
async function readJSON<T>(path:string,options?:RequestInit):Promise<T>{
 const response=await fetch(path,{cache:"no-store",...options});
 if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
 const data=await response.json();
 if(data?.ok===false)throw operatorRequestError(data,response.status);
 return data as T;
}
function normalize(key:string,value:string|boolean):string|number|boolean {
 if(typeof value==="boolean")return value;
 if(INT_KEYS.has(key)){
  if(!/^[0-9]{1,6}$/.test(value))throw operatorRequestError({message:`Nhập số nguyên cho mục ${fieldLabel(key)}.`},400,"SETTINGS_INTEGER_REQUIRED");
  return Number(value);
 }
 if(DECIMAL_KEYS.has(key)){
  if(!/^(?:[0-9]+)(?:\.[0-9]+)?$/.test(value))throw operatorRequestError({message:`Nhập số hợp lệ cho mục ${fieldLabel(key)}.`},400,"SETTINGS_NUMBER_REQUIRED");
  return value;
 }
 return value;
}
type FieldPresentation={label:string;help:string;unit?:string};
const FIELD_PRESENTATION:Record<string,FieldPresentation>={
 max_risk_per_trade_pct:{label:"Max Risk/Trade (%)",help:"Ngân sách mỗi lệnh theo equity. Sizing theo phần trăm dùng tối đa 95% ngân sách để chừa dự phòng.",unit:"%"},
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
const SETUP_STATES=new Map([
 ["READY","Sẵn sàng"],["SETUP_REQUIRED","Cần cài đặt"],["NOT_CHECKED","Chưa kiểm tra"],
 ["CONNECTED","Đã kết nối"],["NOT_CONNECTED","Chưa kết nối"],["NOT_PROVISIONED","Chưa thiết lập"],
 ["CONTROL_STATE_UNAVAILABLE","Không đọc được trạng thái giao dịch"],["MISSING","Còn thiếu"],
 ["CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED","Đã ARM · chưa xác minh điều kiện gửi lệnh"],
 ["DISARMED","Chưa cho phép mở lệnh"],["DISABLED_UNTIL_OWNER_AUTHORIZATION","Chưa cho phép mở lệnh"],
]);
const SERVICE_STATES=new Map([
 ["active","Đang chạy"],["waiting","Đang chờ"],["inactive","Đã dừng"],["failed","Bị lỗi"],
 ["activating","Đang khởi động"],["deactivating","Đang dừng"],["reloading","Đang tải lại"],
]);
const EXECUTION_SOURCES=new Map([
 ["OVERRIDE","thiết lập của chủ hệ thống"],["OVERRIDE_INVALID","thiết lập của chủ hệ thống không hợp lệ"],
 ["ENV","biến môi trường"],["CONFIG","tệp cấu hình"],
]);
const EXECUTION_WARNINGS=new Map([
 ["EXECUTION_CONFIG_INVALID","Giá trị công tắc gửi lệnh trong tệp cấu hình không hợp lệ."],
 ["ENV_OVERRIDES_CONFIG","Biến môi trường đặt giá trị khác với tệp cấu hình."],
 ["EXECUTION_OVERRIDE_INVALID","Thiết lập gửi lệnh của chủ hệ thống không hợp lệ; hệ thống đang khóa gửi lệnh mới."],
]);
const PROVIDER_FAILURES=new Map([
 ["AUTH_FAILED","Nhà cung cấp từ chối xác thực. Kiểm tra khóa API và quyền của khóa."],
 ["TRANSPORT_ERROR","Không kết nối được với nhà cung cấp. Kiểm tra địa chỉ và kết nối mạng."],
 ["PROVIDER_HTTP_ERROR","Nhà cung cấp trả về lỗi khi thử kết nối."],
 ["INVALID_DECISION_FORMAT","Mô hình phản hồi sai định dạng quyết định."],
 ["EMPTY_RESPONSE","Mô hình trả về phản hồi rỗng."],
 ["VISION_UNSUPPORTED_OR_EMPTY","Mô hình không trả về kết quả thử ảnh. Kiểm tra khả năng xử lý ảnh của mô hình."],
]);
const TELEGRAM_FAILURES=new Map([
 ["NOT_CONFIGURED","Thiếu token bot hoặc ID cuộc trò chuyện Telegram."],
 ["AUTH_FAILED","Telegram từ chối xác thực bot. Kiểm tra token."],
 ["CHAT_UNAVAILABLE","Bot không gửi được vào cuộc trò chuyện này. Kiểm tra ID và quyền gửi."],
 ["TRANSPORT_ERROR","Không gửi được tin thử tới Telegram. Kiểm tra kết nối rồi thử lại."],
]);
const LEVEL_VALIDATION=new Map([
 ["LEVEL_DECIMAL_INVALID","Nhập tỷ lệ rủi ro dưới dạng số thập phân hợp lệ."],
 ["LEVEL_PERCENT_OUT_OF_RANGE","Tỷ lệ rủi ro phải lớn hơn 0% và không vượt quá 100%."],
 ["LEVEL_BANDS_INVALID","Cần từ 2 đến 64 dải Level."],
 ["LEVEL_BOUNDARY_INVALID","Giới hạn của mỗi dải Level phải là số nguyên hợp lệ."],
 ["LEVEL_LAST_BAND_MUST_BE_UNBOUNDED","Dải Level cuối cùng không được đặt giới hạn trên."],
]);
const surface:React.CSSProperties={background:"#0b131c",border:"1px solid rgba(0,242,254,.15)",borderRadius:"6px",padding:"12px"};
const muted:React.CSSProperties={color:"#94adbf",fontSize:"11px",lineHeight:1.55};
export function SetupConsole({owner,pollMs=10000}:{owner:boolean;pollMs?:number}){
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
 const [providerTests,setProviderTests]=useState<Record<string,ProviderTest>>({});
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
 const [pendingSwitch,setPendingSwitch]=useState<PendingSwitch|null>(null);
 const [switchRecoveryNotice,setSwitchRecoveryNotice]=useState("");
 const [showActiveAllConfirm,setShowActiveAllConfirm]=useState(false);
 const [activeAllBusy,setActiveAllBusy]=useState(false);
 const [disarmNotice,setDisarmNotice]=useState<string|null>(null);
 const [mt5Server,setMt5Server]=useState("");
 const [mt5Login,setMt5Login]=useState("");
 const [mt5Password,setMt5Password]=useState("");
 const [mt5LoginBusy,setMt5LoginBusy]=useState(false);
 const [busy,setBusy]=useState(false),[error,setError]=useState<SetupError|null>(null),[message,setMessage]=useState("");
 const [runtimeWarning,setRuntimeWarning]=useState<{summary:string;units:string[]}|null>(null);
 const [saveReadback,setSaveReadback]=useState<SaveReadback|null>(null);
 const [readbackFailedSection,setReadbackFailedSection]=useState<SectionKey|null>(null);
 const clearFeedback=()=>{setError(null);setMessage("");setRuntimeWarning(null);};
 const liveArmed=snapshot?.readiness.trading==="CONTROL_ARMED_EXECUTION_GATES_UNVERIFIED";
 const bindDialogRef=useDialogFocus<HTMLElement>({open:showBindConfirm,onClose:()=>setShowBindConfirm(false),busy});
 const switchDialogRef=useDialogFocus<HTMLElement>({open:showSwitchConfirm&&Boolean(preview),onClose:()=>{setShowSwitchConfirm(false);setSwitchRecoveryNotice("");},busy});
 const serviceDialogRef=useDialogFocus<HTMLElement>({open:Boolean(pendingSvc),onClose:()=>setPendingSvc(null),busy:svcBusy!==null});
 const activeAllDialogRef=useDialogFocus<HTMLElement>({open:showActiveAllConfirm,onClose:()=>setShowActiveAllConfirm(false),busy:activeAllBusy});
 const disarmDialogRef=useDialogFocus<HTMLElement>({open:Boolean(disarmNotice),onClose:()=>setDisarmNotice(null)});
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
  setSvcBusy(unit);clearFeedback();
  try{
   const res=await readJSON<{ok:boolean;result:{outcome:string;error?:string|null;message?:string;after?:{status:string}}}>("/api/owner/service-control",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({unit,action}),
   });
   const {outcome,after}=res.result;
   if(outcome==="SUCCESS"||outcome==="ACCEPTED"){
    const label=outcome==="SUCCESS"?"Đã xác minh thao tác":"Đã gửi yêu cầu chạy; chưa xác minh hoàn tất";
    setMessage(`${unit} · ${label}${after?.status?" · "+(SERVICE_STATES.get(after.status)??"Chưa xác định trạng thái"):""}`);
    setPendingSvc(null);
   }else{
    setError({cause:operatorRequestError(res.result,200,"SERVICE_ACTION_"+outcome),fallback:outcome==="FAILED"
     ?"Thao tác dịch vụ không thành công.":"Chưa xác minh được kết quả thao tác dịch vụ."});
   }
   await refreshServices();
  }catch(cause){setError({cause,fallback:"Chưa xác minh được kết quả thao tác dịch vụ."});}finally{setSvcBusy(null)}
 };
 const runActiveAll=async()=>{
  if(!owner||activeAllBusy)return;
  setActiveAllBusy(true);clearFeedback();
  try{
   const data=await readJSON<{result:{results:Array<{unit:string;ok:boolean}>}}>("/api/owner/service-active-all",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({}),
   });
   setShowActiveAllConfirm(false);
   const failed=data.result.results.filter(unit=>!unit.ok);
   if(failed.length){
    setRuntimeWarning({summary:`Đã gửi yêu cầu kích hoạt; ${failed.length} mục không kích hoạt thành công.`,units:failed.map(unit=>unit.unit)});
    await refreshServices();
   }else{
    setMessage("Đã gửi yêu cầu kích hoạt toàn bộ dịch vụ và lịch chạy. Đang tải lại giao diện…");
    window.setTimeout(()=>{try{window.location.reload();}catch{}},900);
   }
  }catch(cause){setError({cause,fallback:"Chưa xác minh được yêu cầu kích hoạt toàn bộ dịch vụ."});}finally{setActiveAllBusy(false)}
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
  setTgTestBusy(true);clearFeedback();
  try{
   const res=await readJSON<{ok:boolean;result:{delivered:boolean;status:string;message?:string;message_id?:number|null;error_code?:string|null}}>("/api/owner/telegram-test",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({chat_id:botChatId.trim()||undefined,bot_token:botToken.trim()||undefined}),
   });
   if(res.result.delivered)setMessage(`Đã gửi tin thử thành công (message_id=${res.result.message_id??"—"}) · chưa tự lưu`);
   else setError({cause:operatorRequestError({error:res.result.error_code,message:res.result.message},200,res.result.status),
    fallback:TELEGRAM_FAILURES.get(res.result.status)??"Gửi tin thử Telegram thất bại."});
  }catch(cause){setError({cause,fallback:"Không gửi được tin thử Telegram."});}finally{setTgTestBusy(false)}
 };
 const saveTelegramBot=async()=>{
  if(!owner||botBusy||busy)return;
  setBotBusy(true);clearFeedback();setBotNotice("");
  try{
   const res=await readJSON<{ok:boolean;result:BotSettingsSnapshot}>("/api/owner/telegram-bot",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({chat_id:botChatId.trim(),bot_token:botToken.trim()}),
   });
   setBotSaved(res.result);setBotChatId(res.result.chat_id);setBotToken(res.result.bot_token_set?SECRET_MASK:"");
   setBotNotice(`Đã lưu Telegram Bot · ${res.result.worker_applied?"Worker đã áp dụng":"Worker chưa xác nhận áp dụng"}`);
   await reload();
  }catch(cause){setError({cause,fallback:"Không xác minh được cấu hình Telegram Bot mới nhất."});}finally{setBotBusy(false)}
 };
 const cancelTelegramBot=()=>{
  if(botSaved){setBotChatId(botSaved.chat_id);setBotToken(botSaved.bot_token_set?SECRET_MASK:"");}
  else{setBotChatId("");setBotToken("");}
  setBotNotice("Đã hủy bản nháp Telegram Bot.");
 };
 const testProviderSlot=async(role:ProviderRole,slot:ProviderSlot)=>{
  const k=`${role}:${slot}`,slotDraft=providerDraft[role][slot];
  if(!owner||providerTestingKey||providerBusy)return;
  setProviderTestingKey(k);clearFeedback();
  try{
   const res=await readJSON<{ok:boolean;result:{ok:boolean;status:string;message?:string;error_code?:string|null;model:string}}>("/api/owner/providers/test",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({role,slot,endpoint:slotDraft.endpoint,model:slotDraft.model,api_key:slotDraft.api_key}),
   });
   const r=res.result;
   setProviderTests(prev=>({...prev,[k]:r.ok?{ok:true,label:`Kết nối thử thành công (${r.model}) · chỉ test, không kích hoạt runtime`}:{ok:false,error:{
    cause:operatorRequestError({error:r.error_code,message:r.message},200,r.status),
    fallback:PROVIDER_FAILURES.get(r.status)??"Thử kết nối nhà cung cấp thất bại.",
   }}}));
  }catch(cause){setProviderTests(prev=>({...prev,[k]:{ok:false,error:{cause,fallback:"Không thử được kết nối nhà cung cấp."}}}));}
  finally{setProviderTestingKey(null)}
 };
 const saveProviders=async()=>{
  if(!owner||providerBusy||busy)return;
  setProviderBusy(true);clearFeedback();setProviderNotice("");
  try{
   const res=await readJSON<{ok:boolean;result:ProviderSnapshot}>("/api/owner/providers",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({roles:providerDraft}),
   });
   setProviderSaved(res.result);syncProviderDraft(res.result);
   setProviderNotice(`Đã lưu cấu hình Provider · ${res.result.worker_applied?"Worker đã áp dụng":"Worker chưa xác nhận áp dụng"}`);
  }catch(cause){setError({cause,fallback:"Không lưu được cấu hình nhà cung cấp."});}finally{setProviderBusy(false)}
 };
 const loginBroker=async()=>{
  if(liveArmed){setDisarmNotice("Đăng nhập MT5");return;}
  if(!owner||busy||mt5LoginBusy)return;
  setMt5LoginBusy(true);clearFeedback();
  try{
   const res=await readJSON<{ok:boolean;result:MT5Preview&{logged_in?:boolean}}>("/api/owner/mt5-login",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({server:mt5Server.trim(),login:mt5Login.trim(),password:mt5Password}),
   });
   setMt5Password("");
   setPreview(res.result);
   setMessage(`Đã đăng nhập MT5 · Account ${res.result.identity.login} · ${res.result.identity.server}`);
  }catch(cause){setError({cause,fallback:"Không xác minh được đăng nhập tài khoản MT5."});}finally{setMt5LoginBusy(false)}
 };
 const cancelProviders=()=>{
  if(providerSaved)syncProviderDraft(providerSaved);
  setProviderTests({});setProviderNotice("Đã hủy thay đổi Provider.");
 };
 const reload=useCallback(async()=>{
  if(!owner)return;
  const fresh=await readJSON<SetupSnapshot>("/api/owner/setup");
  setSnapshot(fresh);
  setReadbackFailedSection(null);
 },[owner]);
 // A confirmed POST is "saved"; only a successful GET is "read back". The two are shown
 // separately so a read failure never makes the Owner retry with a stale CAS revision.
 const markReadback=async(sec:SectionKey,baseMessage:string)=>{
  try{
   await reload();
   setSaveReadback(prev=>prev&&prev.section===sec?{...prev,readback:"confirmed"}:prev);
   setMessage(`${baseMessage} · Đã đọc lại cấu hình.`);
  }catch(cause){
   setReadbackFailedSection(sec);
   setSaveReadback(prev=>prev&&prev.section===sec?{...prev,readback:"failed"}:prev);
   setError({cause,fallback:"Đã lưu cấu hình nhưng không đọc lại được trạng thái; không lưu lại bằng revision cũ. Bấm TẢI LẠI CẤU HÌNH."});
  }
 };
 const retryReadback=async()=>{
  if(!owner||busy)return;
  setBusy(true);setError(null);
  try{await reload();setMessage("Đã đọc lại cấu hình.");}
  catch(cause){setError({cause,fallback:"Vẫn chưa đọc lại được cấu hình; không gửi lại thay đổi bằng revision cũ."});}
  finally{setBusy(false)}
 };
 useEffect(()=>{void refreshServices();},[refreshServices]);
 useEffect(()=>{let alive=true;if(owner){
   void readJSON<SetupSnapshot>("/api/owner/setup").then(data=>{if(alive)setSnapshot(data);}).catch(cause=>{if(alive)setError({cause,fallback:"Không tải được cấu hình cài đặt."});});
  void readJSON<ExecutionSwitchStatus>("/api/owner/execution-switch").then(data=>{if(alive)setExecSwitch(data);}).catch(()=>{if(alive)setExecSwitch(null);});
  void readJSON<ProviderSnapshot>("/api/owner/providers").then(data=>{if(alive){setProviderSaved(data);syncProviderDraft(data);}}).catch(()=>{});
  void readJSON<BotSettingsSnapshot>("/api/owner/telegram-bot").then(data=>{if(alive){setBotSaved(data);setBotChatId(data.chat_id);setBotToken(data.bot_token_set?SECRET_MASK:"");}}).catch(()=>{});
 }return()=>{alive=false};},[owner]);
 useEffect(()=>{
  setPendingSwitch(null);
  setSwitchRecoveryNotice("");
  const fingerprint=preview?.fingerprint;
  if(!fingerprint)return;
  try{setPendingSwitch(readPendingSwitch(localStorage,fingerprint));}
  catch{setPendingSwitch(null);}
 },[preview?.fingerprint]);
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
  if(readbackFailedSection===section){
   setError({cause:Error("SETTINGS_READBACK_REQUIRED"),fallback:"Cần tải lại cấu hình trước khi lưu tiếp; không dùng revision cũ."});
   return;
  }
  setBusy(true);clearFeedback();setSaveReadback(null);
  try{
   const changes=section==="level"
    ? JSON.stringify(serializeLevelDraft(levelDraft))===JSON.stringify(data.fields.bands)?{}
      :{bands:serializeLevelDraft(levelDraft)}
    :Object.fromEntries(Object.entries(draft).filter(([key,value])=>
       String(value)!==String(data.fields[key]??"")).map(([key,value])=>[key,normalize(key,value)]));
    if(Object.keys(changes).length===0){setMessage("Không có thay đổi.");return;}
   const response=await readJSON<{ok:boolean;result:{status:string;requires_restart?:string[]}}>("/api/owner/settings",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({section,expected_revision:data.revision,changes}),
   });
    const requiresRestart=response.result.requires_restart??[];
    const baseMessage=requiresRestart.length?"Đã lưu · cần nạp lại cấu hình.":"Đã lưu cấu hình.";
    setMessage(baseMessage);
    setSaveReadback({section,status:response.result.status,requiresRestart,readback:"pending"});
    await markReadback(section,baseMessage);
  }catch(cause){
   const validation=section==="level"&&cause instanceof Error?LEVEL_VALIDATION.get(cause.message):undefined;
   setError({cause,fallback:validation??"Không xác minh được cấu hình mới. Kiểm tra lại giá trị đã nhập."});
  }finally{setBusy(false)}
 };
 const saveBooleanField=async(key:string,nextValue:boolean)=>{
  if(liveArmed){setDisarmNotice(`Đổi trạng thái ${fieldLabel(key)}`);return;}
  const data=snapshot?.sections[section];
  if(!owner||!data?.revision||busy)return;
  if(readbackFailedSection===section){
   setError({cause:Error("SETTINGS_READBACK_REQUIRED"),fallback:"Cần tải lại cấu hình trước khi lưu tiếp; không dùng revision cũ."});
   return;
  }
  const prevValue=draft[key];
  setDraft(prev=>({...prev,[key]:nextValue}));
  setBusy(true);clearFeedback();setSaveReadback(null);
  try{
   const response=await readJSON<{ok:boolean;result:{status:string;requires_restart?:string[]}}>("/api/owner/settings",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({section,expected_revision:data.revision,changes:{[key]:nextValue}}),
   });
    const requiresRestart=response.result.requires_restart??[];
    const baseMessage=`${fieldLabel(key)}: ${nextValue?"Bật":"Tắt"} · Đã lưu${requiresRestart.length?" · cần nạp lại cấu hình.":"."}`;
    setMessage(baseMessage);
    setSaveReadback({section,status:response.result.status,requiresRestart,readback:"pending"});
    await markReadback(section,baseMessage);
  }catch(cause){
   setDraft(prev=>({...prev,[key]:prevValue}));
   setError({cause,fallback:"Không xác minh được thay đổi cài đặt."});
  }finally{setBusy(false)}
 };
 const checkBroker=async()=>{
  setBusy(true);clearFeedback();setPreview(null);setShowBindConfirm(false);
  try{setPreview(await readJSON<MT5Preview>("/api/owner/mt5-preview"));}
  catch(cause){setError({cause,fallback:"Không kiểm tra được tài khoản MT5."});}finally{setBusy(false)}
 };
 const setExecution=async(enabled:boolean)=>{
  if(!owner||execBusy||busy)return;
  setExecBusy(true);clearFeedback();
  try{
   const data=await readJSON<{ok:boolean;result:{enabled:boolean;source:string;warnings?:string[]}}>(
    "/api/owner/execution-switch",{method:"POST",
     headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
     body:JSON.stringify({enabled,confirmation:enabled?"ENABLE-EXECUTION":"DISABLE-EXECUTION"})});
   setExecSwitch(old=>old?{...old,enabled:data.result.enabled,source:data.result.source,warnings:data.result.warnings??[]}:old);
    setMessage(`${data.result.enabled?"Đã bật":"Đã tắt"} công tắc gửi lệnh mới · có hiệu lực khi tiến trình kiểm tra lần tới.`);
  }catch(cause){setError({cause,fallback:"Không xác minh được thay đổi công tắc gửi lệnh."});}finally{setExecBusy(false)}
 };
 const bindBroker=async()=>{
  if(!preview||!showBindConfirm||busy||!owner||liveArmed)return;
  setBusy(true);clearFeedback();
  try{
   const data=await readJSON<{ok:boolean;result:{status:string;v0:string;currency:string}}>("/api/owner/mt5-bind",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({expected_fingerprint:preview.fingerprint,confirmation:"BIND ACCOUNT"}),
   });
   setMessage(`Đã liên kết MT5 và thiết lập mốc vốn V0 ${data.result.v0} ${data.result.currency} · Giữ DISARM.`);
   setPreview(null);setShowBindConfirm(false);
   await reload();
  }catch(cause){setError({cause,fallback:"Không xác minh được việc liên kết tài khoản MT5."});}finally{setBusy(false)}
 };
 const openSwitchDialog=()=>{
  if(!preview)return;
  if(liveArmed){setDisarmNotice("SWITCH ACCOUNT");return;}
  clearFeedback();setShowBindConfirm(false);
  const defaults:Record<string,string>={};
  for(const [base,opts] of Object.entries(preview.symbol_candidates??{})){if(opts.length>0)defaults[base]=opts[0];}
  try{
   const pending=readPendingSwitch(localStorage,preview.fingerprint);
   if(pending){
    const changed=JSON.stringify(normalizeSwitchMapping(pending.symbol_mapping))!==JSON.stringify(normalizeSwitchMapping(defaults));
    setPendingSwitch(pending);
    setSwitchRequestId(pending.request_id);
    setSwitchMapping(pending.symbol_mapping);
    setSwitchRecoveryNotice(changed
     ?"Yêu cầu chuyển trước đó đã gửi với hợp đồng broker khác. Giữ nguyên yêu cầu cũ để kiểm tra lại; thay đổi mới không được gửi trong lần này."
     :"Có yêu cầu chuyển chưa xác nhận. Bấm xác nhận để kiểm tra lại đúng yêu cầu này; không tạo lần chuyển mới.");
   }else{
    setPendingSwitch(null);
    setSwitchRequestId(crypto.randomUUID());
    setSwitchMapping(normalizeSwitchMapping(defaults));
    setSwitchRecoveryNotice("");
   }
   setShowSwitchConfirm(true);
  }catch(cause){setError({cause,fallback:"Không đọc được yêu cầu chuyển tài khoản đã lưu; chưa gửi thao tác."});}
 };
 const switchBroker=async()=>{
  if(!preview||!showSwitchConfirm||busy||!owner||liveArmed)return;
  setBusy(true);clearFeedback();
  const destination={fingerprint:preview.fingerprint,symbol_mapping:switchMapping};
  try{
   const operation=beginSwitchOperation(localStorage,destination,()=>switchRequestId||crypto.randomUUID());
   const requestId=operation.request_id;
   setSwitchRequestId(requestId);
   setPendingSwitch(operation);
   const data=await readJSON<{ok:boolean;result:{status:string;fingerprint?:string;v0:string;currency:string;restore_failed_units?:string[]}}>("/api/owner/mt5-switch",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({expected_fingerprint:preview.fingerprint,confirmation:"SWITCH ACCOUNT",request_id:requestId,symbol_mapping:normalizeSwitchMapping(switchMapping)}),
   });
   try{
    completeSwitchOperation(localStorage,destination,requestId,{
     fingerprint:String(data.result.fingerprint??""),
     status:String(data.result.status??""),
    });
   }catch(ackCause){
    // No missing-field degradation: without the matching fingerprint and success status
    // the request stays unresolved and is replayed, never re-issued with a new id.
    setError({cause:ackCause,fallback:"Chưa xác minh được danh tính xác nhận của lần chuyển tài khoản; giữ yêu cầu chờ để kiểm tra lại."});
    return;
   }
   setPendingSwitch(null);setSwitchRequestId("");setSwitchMapping({});setSwitchRecoveryNotice("");
   const failedUnits=data.result.restore_failed_units??[];
   if(failedUnits.length>0){
    setRuntimeWarning({summary:`Đã đổi tài khoản (V0 ${data.result.v0} ${data.result.currency}, DISARMED) nhưng ${failedUnits.length} dịch vụ chưa khởi động lại được.`,units:failedUnits});
   }else{
    setMessage(`Đã đổi tài khoản · V0 ${data.result.v0} ${data.result.currency} · Nhật ký mới · Giữ DISARM.`);
   }
   setPreview(null);setShowSwitchConfirm(false);
   try{await reload();}
   catch(cause){
    // The switch ACK is already verified; only the readback failed. Never imply the
    // account switch itself is unverified, and never re-send it.
    setError({cause,fallback:"Đã đổi tài khoản nhưng chưa đọc lại được trạng thái; không gửi lại lệnh chuyển."});
   }
  }catch(cause){
   const conflicting=cause instanceof Error&&cause.message==="SWITCH_OPERATION_DESTINATION_CHANGED";
   setError({cause,fallback:conflicting
    ?"Hợp đồng broker đã thay đổi so với yêu cầu đã gửi; không gửi lần hai."
    :"Chưa xác minh được kết quả chuyển tài khoản; giữ yêu cầu chờ để kiểm tra lại."});
  }finally{setBusy(false)}
 };
 const toggleAlgoTrading=async(enabled:boolean)=>{
  if(!preview||busy||algoBusy||!owner)return;
  setAlgoBusy(true);clearFeedback();
  try{
   const data=await readJSON<{ok:boolean;result:{algo_trading:boolean;changed:boolean}}>("/api/owner/mt5-algo-trading",{
    method:"POST",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
    body:JSON.stringify({enabled}),
   });
   setPreview(old=>old?{...old,algo_trading:data.result.algo_trading}:old);
   setMessage(`Algo Trading: ${data.result.algo_trading?"ON":"OFF"}${data.result.changed?" (đã cập nhật MT5)":" (đang giữ nguyên)"}`);
  }catch(cause){setError({cause,fallback:"Không xác minh được trạng thái Algo Trading trong MT5."});}finally{setAlgoBusy(false)}
 };
 if(!owner)return <div style={muted}>Owner authentication required for First-Run Setup and Settings.</div>;
  const active=snapshot?.sections?.[section];
  const errorNotice=error&&<OwnerErrorNotice error={error.cause} fallback={error.fallback}/>;
 const statusItems:Array<[string,string|undefined]>=[
  ["CORE",snapshot?.readiness.core_config],["JOURNAL",snapshot?.readiness.journal],
  ["BROKER",snapshot?.readiness.broker],["TRADING",snapshot?.readiness.trading],
 ];
 return <div className="lc-setup-root" style={{color:"#d8e9f2"}} role="region" aria-label="First-run setup and settings">
  <div className="lc-setup-tabs lc-setup-worktabs" role="tablist" aria-label="First Run and Settings navigation" onKeyDown={e=>{
   const tabs=Array.from(e.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
   const index=tabs.indexOf(e.target as HTMLButtonElement);
   if(index<0||!["ArrowRight","ArrowLeft","Home","End"].includes(e.key))return;
   e.preventDefault();
   const next=e.key==="Home"?0:e.key==="End"?tabs.length-1:(index+(e.key==="ArrowRight"?1:-1)+tabs.length)%tabs.length;
   tabs[next].focus();tabs[next].click();
  }}>
   <button type="button" role="tab" aria-selected={workTab==="trading"} onClick={()=>setWorkTab("trading")}>Cài đặt giao dịch &amp; thông báo</button>
   <button type="button" role="tab" aria-selected={workTab==="infra"} onClick={()=>setWorkTab("infra")}>Hạ tầng &amp; vận hành</button>
   <button type="button" id="setup-steward-tab" role="tab" aria-selected={workTab==="steward"} aria-controls="setup-steward" onClick={()=>setWorkTab("steward")}>Steward</button>
  </div>
  {workTab==="steward"&&<div role="tabpanel" id="setup-steward" aria-labelledby="setup-steward-tab" style={surface}>
   <StewardPanel owner={owner} pollMs={pollMs}/>
  </div>}
  {workTab==="infra"&&<>
  <section style={surface} className="lc-setup-status">
   <strong className="lc-setup-section-title">SYSTEM STATUS</strong>
   <div className="lc-setup-status-row">
    {statusItems.map(([label,value])=>
      <div className="lc-setup-status-chip" key={label}>
       <span>{label}</span><b>{value?SETUP_STATES.get(value)??"Chưa xác định":"—"}</b>
      </div>)}
   </div>
  </section>
  <section style={surface} className="lc-setup-services">
   <details>
    <summary>
     <strong className="lc-setup-section-title">SERVICE HEALTH</strong>
      <span className="lc-setup-service-total">{services?.services
       ? services.services.filter(item=>item.status==="active"||item.status==="waiting").length+"/"+services.services.length+" active"
       : "Chưa có trạng thái"}</span>
    </summary>
    <div className="lc-setup-service-body">
     <div className="lc-setup-service-toolbar">
      <button type="button" onClick={()=>void refreshServices()}>Refresh</button>
       {owner&&<button type="button" className="lc-provider-save-btn" disabled={activeAllBusy||svcBusy!==null} onClick={()=>{clearFeedback();setShowActiveAllConfirm(true);}}>{activeAllBusy?"Đang kích hoạt…":"Active all"}</button>}
     </div>
     {services?.services?.length
      ? <div className="lc-setup-service-grid">{services.services.map(item=>{
         const badgeCls=item.status==="active"?"is-active":item.status==="waiting"?"is-waiting":"is-failed";
         return <div key={item.unit} className="lc-setup-service-row" title={item.unit}>
          <div className="lc-setup-service-info">
           <span className="lc-setup-service-name">{item.name}</span>
           <b className={`lc-setup-service-badge ${badgeCls}`}>{SERVICE_STATES.get(item.status)??"Chưa xác minh"}{item.status==="waiting"&&item.next_elapse?` · ${item.next_elapse}`:""}</b>
          </div>
          {owner&&item.kind==="daemon"&&<div className="lc-setup-service-actions">
            <button type="button" disabled={svcBusy!==null} onClick={()=>{clearFeedback();setPendingSvc({service:item,action:"start"});}}>Khởi động</button>
            <button type="button" disabled={svcBusy!==null} onClick={()=>{clearFeedback();setPendingSvc({service:item,action:"stop"});}}>Dừng</button>
            <button type="button" disabled={svcBusy!==null} onClick={()=>{clearFeedback();setPendingSvc({service:item,action:"restart"});}}>Khởi động lại</button>
          </div>}
          {owner&&item.kind==="timer"&&<div className="lc-setup-service-actions">
            <button type="button" disabled={svcBusy!==null} onClick={()=>{clearFeedback();setPendingSvc({service:item,action:"run_once"});}}>Chạy ngay</button>
            <button type="button" disabled={svcBusy!==null} onClick={()=>{clearFeedback();setPendingSvc({service:item,action:item.timer_active==="active"?"pause_timer":"resume_timer"});}}>{item.timer_active==="active"?"Tạm dừng lịch":"Tiếp tục lịch"}</button>
          </div>}
         </div>;
        })}</div>
       : <p role="status">Không đọc được trạng thái dịch vụ.</p>}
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
    <button type="button" className="lc-setup-bind-trigger" disabled={busy}
      onClick={()=>{if(liveArmed){setDisarmNotice("BIND ACCOUNT");return;}clearFeedback();setShowSwitchConfirm(false);setShowBindConfirm(true);}}>BIND ACCOUNT</button>
    <button type="button" className="lc-setup-bind-trigger" disabled={busy}
     onClick={openSwitchDialog}>SWITCH ACCOUNT</button>
   </div>}
   {pendingSwitch&&!showSwitchConfirm&&<div className="lc-setup-readback" role="status">
    <p>Yêu cầu SWITCH ACCOUNT chưa xác nhận cho tài khoản này. Không tạo lần chuyển mới.</p>
    <button type="button" disabled={busy} onClick={openSwitchDialog}>KIỂM TRA LẠI YÊU CẦU</button>
   </div>}
  </section>
  <section style={surface} className="lc-setup-execution">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title">ENTRY EXECUTION</strong>
     <span className="lc-setup-service-total">{execSwitch?(execSwitch.enabled?"Đã bật":"Đã tắt")+" · "+(EXECUTION_SOURCES.get(execSwitch.source)??"Chưa xác định nguồn"):"Chưa có trạng thái"}</span>
   </div>
   {execSwitch?<>
    <p role="status">Override {execSwitch.override_present?(execSwitch.override_valid?"present":"INVALID"):"absent"} · Installer env {execSwitch.env_present?"present":"absent"} · YAML {execSwitch.config_enabled===null?"invalid":execSwitch.config_enabled?"true":"false"}</p>
     {execSwitch.warnings.map((warning,index)=><OwnerErrorNotice key={index} error={warning}
      fallback={EXECUTION_WARNINGS.get(warning)??"Có cảnh báo về cấu hình gửi lệnh."}/>)}
    <label className="lc-setup-toggle">
     <input type="checkbox" role="switch" aria-label="Enable execution switch"
      checked={execSwitch.enabled} disabled={busy||execBusy}
      onChange={event=>void setExecution(event.target.checked)}/>
     <span className="lc-setup-toggle-track" aria-hidden="true"><span className="lc-setup-toggle-thumb"/></span>
     <span className="lc-setup-toggle-state">{execSwitch.enabled?"ENABLED":"DISABLED"}</span>
    </label>
    <p className="lc-certification-scope-note">Owner override only. ARM, account binding, certificate, strategy mode and fresh dispatch gates still apply.</p>
    </>:<p role="status">Không đọc được công tắc gửi lệnh.</p>}
  </section>
  </>}
  {workTab==="trading"&&<>
  <section style={surface} className="lc-setup-settings">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title">SETTINGS</strong>
   </div>
    {liveArmed&&<p role="status" className="lc-setup-locked">Hệ thống đang ARM · cần DISARM trước khi sửa cấu hình.</p>}
     {saveReadback&&saveReadback.section===section&&<div className="lc-setup-save-state" role="status">
      <span>SAVE ACK <b>{saveReadback.status}</b></span>
      <span>ĐỌC LẠI <b>{saveReadback.readback==="pending"?"đang đọc lại":saveReadback.readback==="confirmed"?"đã đọc lại":"lỗi đọc lại"}</b></span>
      <span>WORKER ACK <b>chưa xác nhận</b></span>
     </div>}
     {readbackFailedSection===section&&<div className="lc-setup-readback" role="alert">
      <p>Đã lưu cấu hình nhưng chưa đọc lại được. Không gửi lại thay đổi bằng revision cũ.</p>
      <button type="button" disabled={busy} onClick={()=>void retryReadback()}>TẢI LẠI CẤU HÌNH</button>
     </div>}
   <div className="lc-setup-tabs">
     {KEYS.map(key=><button key={key} type="button" aria-pressed={section===key} onClick={()=>{setSection(key);clearFeedback();}}>{SECTION_LABELS[key]}</button>)}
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
       }):active?<OwnerErrorNotice error={active.status} fallback="Mục cấu hình này chưa khả dụng."/>:<p style={muted}>Đang tải cấu hình…</p>}
    </div>
    {section!=="decision"&&<button type="button" style={{marginTop:"12px"}} disabled={!active?.revision||busy||readbackFailedSection===section} onClick={()=>void save()}>SAVE CHANGES</button>}
  </section>
  {section==="decision"&&<section style={surface} className="lc-setup-settings" aria-label="Cấu hình Model và Fallback Provider">
   <div className="lc-setup-heading">
    <strong className="lc-setup-section-title">MODEL &amp; FALLBACK PROVIDERS</strong>
    <span style={muted}>{providerSaved?.saved_at_utc?`Đã lưu · ${providerSaved.worker_applied?"Worker đã áp dụng":"Worker chưa áp dụng"}`:"Chưa có cấu hình provider"}</span>
   </div>
   <p className="lc-provider-usage-note">“Chỉ lưu &amp; test” nghĩa là cấu hình vẫn được lưu và kiểm tra bằng Test API Provider nhưng chưa có consumer runtime; lưu hoặc test không bật provider hay thay đổi routing.</p>
   <div className="lc-provider-groups">
    {PROVIDER_ROLES.map(([role,roleTitle])=>{
     const collapsed=collapsedRoles[role];
     const roleUsage=providerRoleUsage(providerSaved,role);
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
       <div className="lc-provider-card-meta">
        <span className="lc-provider-role-sub">Primary + 2 Fallbacks</span>
        {roleUsage.label&&<span className={`lc-provider-role-runtime is-${roleUsage.kind}`} data-runtime-scope={roleUsage.kind}>{roleUsage.label}</span>}
       </div>
      </div>
      {!collapsed&&<>
       <div className="lc-provider-col-head" aria-hidden="true">
        <span>SLOT</span><span>ENDPOINT URL</span><span>MODEL</span><span>API KEY</span><span>ACTION</span>
       </div>
       {PROVIDER_SLOTS.map(([slot,slotTitle])=>{
        const k=`${role}:${slot}`,val=providerDraft[role][slot],t=providerTests[k];
        const slotState=providerSaved?.roles?.[role]?.[slot];
        const scope=slotState?.runtime_scope;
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
          {scope&&<div className={`lc-provider-usage ${scope==="RUNTIME_CONSUMED"?"is-runtime":"is-saved-only"}`} data-runtime-scope={scope}>
           {scope==="RUNTIME_CONSUMED"?`Runtime đọc: ${slotState?.runtime_consumer??"có consumer"}`:"Chỉ lưu & test — không có runtime consumer"}
          </div>}
          {t&&(t.ok?<div className="lc-provider-result is-pass" role="status">{slotTitle}: {t.label}</div>:
           <div className="lc-provider-result is-fail"><OwnerErrorNotice error={t.error.cause} fallback={t.error.fallback}/></div>)}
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
   <section ref={serviceDialogRef} tabIndex={-1} className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Xác nhận thao tác dịch vụ">
    <div className="lc-setup-confirm-eyebrow">SERVICE CONTROL</div>
    <h2>{pendingSvc.service.name} · {pendingSvc.action}</h2>
    <p>{pendingSvc.service.impact_note||"Thao tác chỉ áp dụng lên unit được chọn, không đổi ARM/KILL."}</p>
     {liveArmed&&pendingSvc.service.executor_sensitive&&<p role="alert" style={{color:"#ff9f9f"}}>Cảnh báo: hệ thống đang ARM — khởi động/restart executor có thể xử lý lệnh đang chờ.</p>}
     {pendingSvc.service.self_disruptive&&(pendingSvc.action==="stop"||pendingSvc.action==="restart")&&<p role="alert" style={{color:"#ff9f9f"}}>Cảnh báo ngắt kết nối: thao tác này dừng/khởi động lại dịch vụ phục vụ chính giao diện này. Nếu chọn Dừng (stop), bạn cần SSH vào máy chủ để bật lại.</p>}
     {errorNotice}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={svcBusy!==null} onClick={()=>setPendingSvc(null)}>Hủy</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={svcBusy!==null} onClick={()=>void runServiceAction(pendingSvc.service.unit,pendingSvc.action)}>{svcBusy?"Đang xử lý…":"Xác nhận"}</button>
    </div>
   </section>
  </div>}
  {showSwitchConfirm&&preview&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section ref={switchDialogRef} tabIndex={-1} className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Confirm MT5 account switch">
    <div className="lc-setup-confirm-eyebrow">ACCOUNT SWITCH</div>
    <h2>Chuyển sang tài khoản MT5 mới</h2>
    {switchRecoveryNotice&&<p role="status" className="lc-setup-recovered">{switchRecoveryNotice}</p>}
    <p className="lc-setup-request-id">request_id <code>{switchRequestId}</code></p>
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
        <select aria-label={`Chọn mã broker cho ${base}`} value={switchMapping[base]??opts[0]} disabled={busy||Boolean(pendingSwitch)} onChange={e=>setSwitchMapping(m=>({...m,[base]:e.target.value}))}>
         {opts.map(opt=><option key={opt} value={opt}>{opt}</option>)}
        </select>
       </label>)}
     </div>
    </div>}
     {errorNotice}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={busy} onClick={()=>{setShowSwitchConfirm(false);setSwitchRequestId("");setSwitchMapping({});}}>Hủy</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={busy||liveArmed} onClick={()=>void switchBroker()}>{busy?"Đang chuyển…":"Xác nhận SWITCH ACCOUNT"}</button>
    </div>
   </section>
  </div>}
  {showBindConfirm&&preview&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section ref={bindDialogRef} tabIndex={-1} className="lc-setup-confirm-box" role="alertdialog" aria-modal="true"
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
     {errorNotice}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={busy} onClick={()=>setShowBindConfirm(false)}>Cancel</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={busy||liveArmed}
      onClick={()=>void bindBroker()}>{busy?"Binding…":"Confirm Bind & Anchor Level 0"}</button>
    </div>
   </section>
  </div>}
  {showActiveAllConfirm&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section ref={activeAllDialogRef} tabIndex={-1} className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Xác nhận Active all">
    <div className="lc-setup-confirm-eyebrow">SERVICE HEALTH · ACTIVE ALL</div>
     <h2>Khởi động lại toàn bộ dịch vụ &amp; timer</h2>
     <p>Hệ thống sẽ bật/khởi động lại toàn bộ service nền và timer FX-AI, sau đó tự tải lại giao diện dashboard.</p>
     {errorNotice}
    <div className="lc-setup-confirm-actions">
     <button type="button" disabled={activeAllBusy} onClick={()=>setShowActiveAllConfirm(false)}>Hủy</button>
     <button type="button" className="lc-setup-confirm-submit" disabled={activeAllBusy} onClick={()=>void runActiveAll()}>{activeAllBusy?"Đang kích hoạt…":"Xác nhận Active all"}</button>
    </div>
   </section>
  </div>}
  {disarmNotice&&<div className="lc-setup-confirm-overlay" role="presentation">
   <section ref={disarmDialogRef} tabIndex={-1} className="lc-setup-confirm-box" role="alertdialog" aria-modal="true" aria-label="Yêu cầu DISARM">
    <div className="lc-setup-confirm-eyebrow">YÊU CẦU AN TOÀN</div>
    <h2>Cần DISARM hệ thống trước</h2>
    <p>Thao tác <b>{disarmNotice}</b> chỉ thực hiện được khi hệ thống đang ở trạng thái <b>DISARM</b>. Vui lòng bấm <b>DISARM</b> trên thanh điều khiển chính rồi thử lại.</p>
    <div className="lc-setup-confirm-actions">
     <button type="button" className="lc-setup-confirm-submit" onClick={()=>setDisarmNotice(null)}>Đã hiểu</button>
    </div>
   </section>
  </div>}
   {!showBindConfirm&&!showSwitchConfirm&&!pendingSvc&&!showActiveAllConfirm&&errorNotice}
   {runtimeWarning&&<div className="lc-auto-update-error">
    <p role="alert">{runtimeWarning.summary}</p>
    <details><summary>Chi tiết lỗi</summary><ul>{runtimeWarning.units.filter(unit=>/^[\w@.-]{1,128}$/.test(unit)).map((unit,index)=><li key={index}><code>{unit}</code></li>)}</ul></details>
   </div>}
  {message&&<p role="status" style={{color:"#8de0c1",fontSize:"12px"}}>{message}</p>}
 </div>;
}
