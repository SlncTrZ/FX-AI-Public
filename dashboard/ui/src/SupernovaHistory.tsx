import {useEffect,useState} from "react";
import type {UIConfig} from "./ui-config";
import {NOVA_GLOW_EVENT} from "./supernova-signal";
import type {NovaGlow} from "./supernova-signal";
import {canonicalSymbol} from "./symbol-contract.mjs";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {ownerErrorCode} from "./owner-messages";
type Event={id:string;receipt_id:number;symbol:string;label:string;verdict:string;confidence:number|null;occurred_at:string;
 reported_at:string;displayed_at:string|null;stage:string;kind:string;view_id:string};
const VERDICTS=new Map([
 ["BUY","Mua"],["SELL","Bán"],["FILLED","Đã khớp lệnh"],["HOT NEWS","Tin đáng chú ý"],["REVIEWED","Đã đánh giá"],
 ["UPTREND","Xu hướng tăng"],["DOWNTREND","Xu hướng giảm"],["RANGE","Đi ngang"],
 ["PASS2_APPROVED","Đã qua vòng đánh giá thứ hai"],["RISK_APPROVED","Đã qua kiểm tra rủi ro"],
 ["RISK_BLOCKED","Bị chặn ở bước kiểm tra rủi ro"],
]);
const EVENT_KINDS=new Map([["news","Tin thị trường"],["signal","Tín hiệu"],["regime","Trạng thái thị trường"],["macro_stage","Đánh giá tin vĩ mô"]]);
const RECEIPT_STAGES=new Map([["displayed","Đã hiển thị"],["saving","Chưa xác nhận lưu lượt hiển thị"],["evicted","Đã thay thế"]]);
const HISTORY_EVENT_ID=/^(?:\d{1,18}|(?:macro|broker):[A-Za-z0-9_.:-]{1,110})$/;
export function SupernovaHistory({limit,pollMs,config}:{limit:number;pollMs:number;config:UIConfig}){
 const [glows,setGlows]=useState<Record<string,NovaGlow>>({});
 useEffect(()=>{
  const update=(event:globalThis.Event)=>{
   const glow=(event as CustomEvent<NovaGlow>).detail;
   if(!glow||typeof glow.id!=="string"||!Number.isFinite(glow.energy))return;
   setGlows(previous=>{const next={...previous};if(glow.energy<=.01)delete next[glow.id];else next[glow.id]=glow;return next});
  };
  window.addEventListener(NOVA_GLOW_EVENT,update);return()=>window.removeEventListener(NOVA_GLOW_EVENT,update);
 },[]);
 const [events,setEvents]=useState<Event[]>([]),[localEvents,setLocalEvents]=useState<Event[]>([]);
 const [error,setError]=useState<{cause:unknown}|null>(null);
 const [receiptFailed,setReceiptFailed]=useState(false);
 const visible=[...localEvents.filter(l=>!events.some(e=>e.id===l.id&&e.view_id===l.view_id)),...events].slice(0,limit);
 useEffect(()=>{
  let disposed=false,busy=false;
  const poll=async()=>{
   if(busy||disposed)return;busy=true;
   try{
    const response=await fetch("/api/visual-history",{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
     if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status);
    const data=await response.json();
     if(data?.source!=="forex_ai_visual_history"||!Array.isArray(data.events))throw Error("INVALID_VISUAL_HISTORY");
     if(!disposed){setEvents(data.events);setError(null)}
    }catch(cause){if(!disposed)setError({cause})}finally{busy=false}
  };
  const observed=(event:globalThis.Event)=>{
   const detail=(event as CustomEvent).detail;
   if(detail?.event?.id&&detail?.view_id&&["displayed","evicted"].includes(detail.stage)){
    const local={...detail.event,view_id:detail.view_id,receipt_id:0,reported_at:detail.reported_at,
     displayed_at:detail.stage==="displayed"?detail.reported_at:null,stage:detail.stage==="displayed"?"saving":"evicted"};
    setLocalEvents(previous=>[local,...previous.filter(e=>e.id!==local.id||e.view_id!==local.view_id)].slice(0,limit));
   }
   void poll();
  };
   const failed=()=>setReceiptFailed(true);
  void poll();const timer=setInterval(()=>void poll(),pollMs);
  window.addEventListener("forex-ai:visual-event",observed);window.addEventListener("forex-ai:visual-receipt-error",failed);
  return()=>{disposed=true;clearInterval(timer);window.removeEventListener("forex-ai:visual-event",observed);window.removeEventListener("forex-ai:visual-receipt-error",failed)};
 },[pollMs,limit]);
 return <section className="lc-panel lc-supernova-history" aria-label="Supernova history">
  <div className="lc-panel-title"><span>06 / SUPERNOVA HISTORY</span><span>{visible.length}</span></div>
   <div className="lc-history-list">{visible.map(event=>{
    const conditions=/^(\d+\/\d+)(?: (BUY|SELL))?$/.exec(event.label);
    const verdict=VERDICTS.get(event.verdict)??"Đã ghi nhận kết quả";
    const stage=RECEIPT_STAGES.get(event.stage)??"Chưa xác định trạng thái hiển thị";
    const details=[HISTORY_EVENT_ID.test(event.id)?`#${event.id}`:null,ownerErrorCode(event.verdict)].filter(Boolean);
    return <article key={event.view_id+":"+event.id} className={"lc-history-event "+event.kind+(event.stage!=="evicted"&&glows[event.id]?" is-supernova-glow":"")} style={{"--nova-energy":config.effects.enableGlow&&event.stage!=="evicted"?(glows[event.id]?.energy??0)*config.effects.historyGlowIntensity:0,"--nova-color":glows[event.id]?.color??"#ce7aff"} as React.CSSProperties} data-event-id={event.id}>
     <div><i className="lc-history-dot"/><strong>{canonicalSymbol(event.symbol)}</strong><time dateTime={event.displayed_at||event.reported_at} title={(event.displayed_at||event.reported_at)+" · UTC"}>{new Date(event.displayed_at||event.reported_at).toLocaleTimeString("vi-VN",{timeZone:"Asia/Ho_Chi_Minh",hour12:false})}</time></div>
     <p>{EVENT_KINDS.get(event.kind)??"Sự kiện"} · {verdict}{conditions?` · ${conditions[1]} điều kiện${conditions[2]?` (${VERDICTS.get(conditions[2])})`:""}`:""}{event.confidence!=null?" · "+Math.round(event.confidence*100)+"%":""}</p>
     <p>{stage}</p>
     {details.length>0&&<details><summary>Chi tiết sự kiện</summary><code>{details.join(" · ")}</code></details>}
    </article>;
   })}
   {!visible.length&&!error&&<p className="lc-empty-history">Đang chờ sự kiện Supernova tiếp theo.</p>}</div>
   {error&&<OwnerErrorNotice error={error.cause} fallback="Không tải được lịch sử Supernova."/>}
   {receiptFailed&&<OwnerErrorNotice error="VISUAL_RECEIPT_NOT_SAVED" fallback="Có lượt hiển thị Supernova chưa được lưu vào nhật ký."/>}
 </section>;
}
