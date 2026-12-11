import {useEffect,useState} from "react";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {ownerErrorCode} from "./owner-messages";

type Event = {name:string; currency:string; impact:string|null; starts_at_utc:string; affected_assets:string[]; blackout_start_utc:string|null; blackout_end_utc:string|null};
type Snapshot = {state:string; updated_at_utc:string|null; coverage_end_utc:string|null; pre_minutes:number|null; post_minutes:number|null; upcoming:Event[]};
const timeZone = "Asia/Ho_Chi_Minh";
const calendarDay = new Intl.DateTimeFormat("vi-VN", {timeZone});
const calendarClock = new Intl.DateTimeFormat("vi-VN", {timeZone, hour:"2-digit", minute:"2-digit", hourCycle:"h23"});
const validDate = (value:string|null) => {
 const date = value ? new Date(value) : null;
 return date && Number.isFinite(date.getTime()) ? date : null;
};
const time = (value:string|null) => validDate(value)?.toLocaleString("vi-VN", {timeZone}) ?? "—";
function blackoutRange(start:string|null, end:string|null) {
 const from = validDate(start), to = validDate(end);
 if (from && to && calendarDay.format(from) !== calendarDay.format(to)) {
  return `${time(start)} → ${time(end)}`;
 }
 return `${from ? calendarClock.format(from) : "—"} → ${to ? calendarClock.format(to) : "—"}`;
}
const labels:Record<string,string>={FRESH:"Lịch còn hiệu lực",MISSING:"Thiếu lịch",STALE:"Lịch quá hạn",INVALID:"Lịch không hợp lệ",COVERAGE_UNVERIFIED:"Chưa xác minh đủ khoảng thời gian"};

export function EconomicCalendar({summaryOnly=false}:{summaryOnly?:boolean}){
 const [data,setData]=useState<Snapshot|null>(null), [loadError,setLoadError]=useState<unknown>(null);
 useEffect(()=>{
  let disposed=false, pending=false;
  const load=async()=>{
   if(pending)return;
   pending=true;
   try{
    const response=await fetch("/api/economic-calendar",{cache:"no-store",signal:AbortSignal.timeout(5000)});
     if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status,"ECONOMIC_CALENDAR_UNAVAILABLE");
     const next=await response.json() as Snapshot;
     if(!Array.isArray(next?.upcoming)||!Object.hasOwn(labels,next.state))throw Error("ECONOMIC_CALENDAR_RESPONSE_INVALID");
     if(!disposed){setData(next);setLoadError(null);}
    }catch(error){if(!disposed){setLoadError(ownerErrorCode(error)?error:"ECONOMIC_CALENDAR_UNAVAILABLE");setData(null);}}
   finally{pending=false;}
  };
  void load();
  const interval=window.setInterval(()=>void load(),30_000);
  return()=>{disposed=true;window.clearInterval(interval);};
 },[]);
  const label=data?(labels[data.state]??"Lịch chưa xác minh"):"Đang tải lịch";
  const tone = loadError ? "failed" : data ? (data.state === "FRESH" ? "fresh" : "warning") : "loading";

 return (
  <div className={`lc-calendar-panel${summaryOnly ? " lc-calendar-summary" : ""}`}>
   <header className="lc-calendar-header">
    <div className="lc-calendar-status" role="status" data-tone={tone}>
      {loadError ? <OwnerErrorNotice error={loadError} fallback="Không đọc được trạng thái lịch."/> :
       <strong className="lc-calendar-badge">{label}</strong>}
      {tone === "warning" && <details><summary>Chi tiết lỗi</summary><code>ECONOMIC_CALENDAR_{data?.state}</code></details>}
     <span className="lc-calendar-updated">
      Cập nhật hợp lệ: <time dateTime={data?.updated_at_utc ?? undefined}>{time(data?.updated_at_utc ?? null)}</time> · GMT+7
     </span>
     {(tone === "warning" || tone === "failed") && (
      <span className="lc-calendar-warning">Không mở lệnh mới khi lịch chưa xác minh</span>
     )}
    </div>
    {!summaryOnly && (
     <div className="lc-calendar-meta">
      <span className="lc-calendar-chip">Nguồn: <strong>Forex Factory</strong></span>
      <span className="lc-calendar-chip">Phạm vi đến <time dateTime={data?.coverage_end_utc ?? undefined}>{time(data?.coverage_end_utc ?? null)}</time></span>
      <span className="lc-calendar-chip">Cửa sổ chặn: <strong>{data?.pre_minutes ?? "—"} phút trước / {data?.post_minutes ?? "—"} phút sau</strong></span>
      <span className="lc-calendar-chip lc-calendar-zone">Giờ GMT+7</span>
     </div>
    )}
   </header>
   {!summaryOnly && data && (
    data.upcoming.length > 0 ? (
     <ul className="lc-calendar-events" aria-label="Economic calendar events" role="list" tabIndex={0}>
      {data.upcoming.map(event => (
       <li className="lc-calendar-event" key={`${event.starts_at_utc}:${event.currency}:${event.name}`}>
        <div className="lc-calendar-event-main">
         <time className="lc-calendar-event-time" dateTime={event.starts_at_utc}>{time(event.starts_at_utc)}</time>
         <span className="lc-calendar-chip lc-calendar-currency">{event.currency}</span>
         <strong className="lc-calendar-event-title">{event.name}</strong>
         <span className="lc-calendar-chip lc-calendar-impact" data-impact={event.impact?.toLowerCase()}>
          {event.impact ?? "Chưa rõ tác động"}
         </span>
        </div>
        {event.affected_assets.length > 0 && (
         <div className="lc-calendar-blackout">
          <span className="lc-calendar-assets">
           Chặn {event.affected_assets.map((asset, index) => (
            <span key={`${asset}:${index}`}><span className="lc-calendar-chip lc-calendar-asset">{asset}</span>{index < event.affected_assets.length - 1 ? ", " : ""}</span>
           ))}
          </span>
          <span className="lc-calendar-range"> · {blackoutRange(event.blackout_start_utc, event.blackout_end_utc)}</span>
         </div>
        )}
       </li>
      ))}
     </ul>
    ) : data.state === "FRESH" && (
     <p className="lc-calendar-empty">Không có sự kiện sắp tới trong phần lịch đã xác minh.</p>
    )
   )}
  </div>
 );
}
