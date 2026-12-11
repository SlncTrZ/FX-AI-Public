import {useCallback,useEffect,useRef,useState} from "react";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {ownerErrorCode} from "./owner-messages";
import type {NewsItem,NewsPass1Asset,NewsResponse} from "./types";
import type {UIConfig} from "./ui-config";

export type NewsAsset="xau"|"btc";
export type NewsMeteorMeta={
 news_id?:string;
 macro_flow_id?:string|null;
 meteor_id?:string|null;
 direction?:"BUY"|"SELL"|"NONE";
 impact_score?:number|null;
 direction_confidence?:number|null;
 headline?:string;
 reviewed_at?:string;
 macroPass1?:boolean;
};

const pct=(v:number|null|undefined)=>v==null?"—":v.toFixed(2);

export function NewsTerminal({onMeteor,config}:{onMeteor:(fingerprint:string,asset:NewsAsset,meta?:NewsMeteorMeta)=>void;config:UIConfig["news"]}){
 const [items,setItems]=useState<NewsItem[]>([]);
  const [state,setState]=useState<"CONNECTING"|"LIVE"|"UNAVAILABLE">("CONNECTING");
  const [loadError,setLoadError]=useState<unknown>(null);
 const initialized=useRef(false);
 const known=useRef(new Set<string>());
 const viewport=useRef<HTMLDivElement|null>(null);
 const meteor=useRef(onMeteor);
 useEffect(()=>{meteor.current=onMeteor},[onMeteor]);
 const getNews=useCallback(async (signal:AbortSignal)=>{
  const response=await fetch("/api/news",{cache:"no-store",signal});
   if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status,"NEWS_API_UNAVAILABLE");
  return await response.json() as NewsResponse;
 },[]);
 useEffect(()=>{
  let disposed=false;
  const poll=async()=>{
   const controller=new AbortController(),timeout=window.setTimeout(()=>controller.abort(),4500);
   try{
    const response=await getNews(controller.signal);
    if(disposed)return;
    const latest=response.news.slice(-config.maxVisibleItems);
    // A story re-reviewed after D3 outage may earn its first real score.
    // Distinguish score state changes from recurring polls, not from URL alone.
    const signature=(item:NewsItem)=>`${item.news_id || item.fingerprint}:${item.status}:${item.relevance.xau}:${item.relevance.btc}:${item.pass1?.xau?.passed}:${item.pass1?.btc?.passed}`;
    const newItems=latest.filter(item=>!known.current.has(signature(item)));
    latest.forEach(item=>known.current.add(signature(item)));
     setItems(latest);
     setState("LIVE");
     setLoadError(null);
    if(initialized.current){
     for(const item of newItems){
      if(item.status!=="REVIEWED")continue;
      for(const asset of ["xau","btc"] as const){
       const p1=item.pass1?.[asset];
       if(p1){
        if(p1.passed&&(p1.direction==="BUY"||p1.direction==="SELL")){
         window.setTimeout(()=>{
          if(!disposed)meteor.current(item.fingerprint,asset,{
           news_id:item.news_id,
           macro_flow_id:p1.macro_flow_id,
           meteor_id:p1.meteor_id,
           direction:p1.direction,
           impact_score:p1.impact_score,
           direction_confidence:p1.direction_confidence,
           headline:item.headline,
           reviewed_at:item.reviewed_at,
           macroPass1:true,
          });
         },80);
        }
       }else if(item.relevance[asset]!=null&&item.relevance[asset]>=0.7){
        // Legacy V1 reviewed evidence only, never replay historical rows on mount.
        window.setTimeout(()=>{if(!disposed)meteor.current(item.fingerprint,asset)},80);
       }
      }
     }
    }
    initialized.current=true;
    }catch(error){if(!disposed){setLoadError(ownerErrorCode(error)?error:"NEWS_API_UNAVAILABLE");setState("UNAVAILABLE");}}
   finally{window.clearTimeout(timeout)}
  };
  void poll();
  const interval=window.setInterval(()=>void poll(),config.pollMs);
  return()=>{disposed=true;window.clearInterval(interval)};
 },[getNews,config.pollMs,config.maxVisibleItems]);
 useEffect(()=>{
  const el=viewport.current;
  if(el)el.scrollTop=el.scrollHeight;
 },[items]);
 const renderPass1Badge=(label:string,asset:"xau"|"btc",score:number|null,p1:NewsPass1Asset|undefined,active:boolean)=>{
  const cls=active?(asset==="xau"?"lc-news-score-gold":"lc-news-score-btc"):"";
  if(p1?.passed&&(p1.direction==="BUY"||p1.direction==="SELL")){
   const dirCls=p1.direction==="BUY"?"lc-news-p1-buy":"lc-news-p1-sell";
   return <span className={`lc-news-p1-badge ${dirCls} ${cls}`} title={`P1 PASS ${p1.asset}: ${p1.direction} · Impact ${pct(p1.impact_score)} · DirConf ${pct(p1.direction_confidence)}`}>
    {label} P1 PASS · {p1.direction} {pct(p1.direction_confidence)}
   </span>;
  }
  if(p1&&!p1.passed){
   return <span className={`lc-news-p1-badge lc-news-p1-reject ${cls}`} title={`P1 REJECT ${p1.asset}: ${p1.reason||"REJECTED"} · Impact ${pct(p1.impact_score)}`}>
    {label} P1 REJECT {pct(score)}
   </span>;
  }
  return <span className={cls}>{label} {pct(score)}</span>;
 };
 return <section className="lc-panel lc-news-panel" aria-label="D3 analyzed news terminal">
   <div className="lc-panel-title"><span>04 / NEWS</span><span className="lc-news-head-state">{state==="LIVE"?"● READY":state==="CONNECTING"?"○ CONNECTING":"○ Lỗi tải tin"}</span></div>
   {loadError ? <OwnerErrorNotice error={loadError} fallback="Không tải được bảng tin."/> : null}
   <div className="lc-news-viewport" ref={viewport} role="log" aria-live="off" aria-relevant="additions">
    {items.length===0?(state!=="UNAVAILABLE"&&<div className="lc-news-empty">AWAITING REVIEWED NEWS</div>):
    items.map(item=>{
     const x=item.relevance.xau,b=item.relevance.btc;
     const p1x=item.pass1?.xau,p1b=item.pass1?.btc;
     const reviewed=item.status==="REVIEWED";
     const irrelevant=reviewed&&!p1x?.passed&&!p1b?.passed&&x!=null&&b!=null&&x<0.4&&b<0.4;
     const gold=reviewed&&(Boolean(p1x?.passed)||(x!=null&&x>=0.4));
     const cyan=reviewed&&(Boolean(p1b?.passed)||(b!=null&&b>=0.4));
     const highGold=Boolean(p1x?.passed)||(gold&&x!>=0.7),highCyan=Boolean(p1b?.passed)||(cyan&&b!>=0.7);
     const cls=["lc-news-line",irrelevant?"lc-news-dismissed":"",
      gold?"lc-news-gold":"",cyan?"lc-news-btc":"",
      highGold?"lc-news-strong-gold":"",highCyan?"lc-news-strong-btc":""].filter(Boolean).join(" ");
     return <div className={cls} key={item.news_id || item.fingerprint} data-news-id={item.news_id||item.fingerprint}
       title={item.source+" · "+item.published_at+" · D3 "+item.status}>
      <span className="lc-news-prefix" aria-hidden="true">›</span>
      <span className="lc-news-title">{item.headline}{item.status==="RESEARCH_ONLY"&&item.research_text&&<small style={{display:"block",whiteSpace:"normal"}}>{item.research_text}</small>}</span>
      <span className="lc-news-scores">
       {reviewed?<>{renderPass1Badge("Au","xau",x,p1x,gold)}{renderPass1Badge("₿","btc",b,p1b,cyan)}</>:
         <span>{item.status==="RESEARCH_ONLY"?"RESEARCH ONLY":item.status==="INGESTED"?"D3 PENDING":"NO AI SCORE"}</span>}
      </span>
     </div>;
    })
   }
   <div className="lc-news-prompt-line" aria-hidden="true">
    <span className="lc-news-prefix">›</span>
    <span className="lc-news-cursor" />
   </div>
  </div>
 </section>;
}
