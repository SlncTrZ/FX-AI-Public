import {useEffect,useRef,useState} from "react";
import {releaseHeaders} from "./release";
import {NOVA_GLOW_EVENT,isHighConfidenceNova} from "./supernova-signal";
import {createPortal} from "react-dom";
import {createMeteorEngine} from "./meteor-engine.js";
import type {MeteorEngine,SkyMeteor,BoostMeteor} from "./meteor-engine.js";
import type {UIConfig} from "./ui-config";
import type {OrbitalNode} from "./types";
import {canonicalSymbol} from "./symbol-contract.mjs";

export type BurstEvent={
 id:string;symbol:string;label:string;verdict:string;confidence:number|null;
 passed?:number|null;total?:number|null;occurred_at:string;
 kind?:"signal"|"news"|"regime"|"macro_stage";
 meteor_id?:string;macro_flow_id?:string;news_id?:string;
 side?:string;stage?:string;reason?:string;headline?:string;
 impact_score?:number|null;direction_confidence?:number|null;
 candidate_id?:string|null;
};
type Burst={event:BurstEvent;target:SkyMeteor;flyer:SkyMeteor;boost:BoostMeteor|null;color:number;
 phase:"flight"|"boost"|"burst";startedAt:number;fromX:number;fromY:number;burstAt:number};

export function OrbitalGraph({nodes,config,reportReceipts=false}:{nodes:OrbitalNode[];config:UIConfig;reportReceipts?:boolean}){
 const canvasRef=useRef<HTMLCanvasElement>(null),overlayRef=useRef<HTMLCanvasElement>(null);
 const engineRef=useRef<MeteorEngine|null>(null),pool=useRef<SkyMeteor[]>([]),bursts=useRef<Burst[]>([]);
 const size=useRef({w:1,h:1}),seen=useRef(new Set<string>()),cursor=useRef<number|null>(null);
 const macroStages=useRef(new Map<string,{stage:string;reason?:string}>());
 const nodeReady=useRef(false),timers=useRef(new Map<string,ReturnType<typeof setTimeout>>());
 const cfg=useRef(config);cfg.current=config;
 const receiptEnabled=useRef(reportReceipts);receiptEnabled.current=reportReceipts;
 const viewId=useRef(crypto.randomUUID());
 const [active,setActive]=useState<{id:string;phase:string}[]>([]);
 const [cards,setCards]=useState<{event:BurstEvent;color:string}[]>([]);
 const cardsRef=useRef(new Set<string>());cardsRef.current=new Set(cards.map(c=>c.event.id));
 const sync=()=>setActive(bursts.current.map(b=>({id:b.event.id,phase:b.phase})));
 const report=(b:Burst,stage:"displayed"|"evicted")=>{
  const receipt={view_id:viewId.current,event:b.event,stage};
  window.dispatchEvent(new CustomEvent("forex-ai:visual-event",{detail:{...receipt,reported_at:new Date().toISOString()}}));
  if(receiptEnabled.current)void fetch("/api/visual-receipts",{
   method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1",...releaseHeaders},
   body:JSON.stringify(receipt),
  }).then(response=>{if(!response.ok)window.dispatchEvent(new CustomEvent("forex-ai:visual-receipt-error"));else window.dispatchEvent(new Event("forex-ai:visual-event"))})
    .catch(()=>window.dispatchEvent(new CustomEvent("forex-ai:visual-receipt-error")));
 };
 const glow=(b:Burst,energy:number)=>{if(isHighConfidenceNova(b.event))window.dispatchEvent(new CustomEvent(NOVA_GLOW_EVENT,{detail:{id:b.event.id,energy,color:engineRef.current?.palettes[b.color].hex??"#ce7aff"}}))};
 const remove=(id:string,evicted=false)=>{
  const b=bursts.current.find(b=>b.event.id===id);
  if(b){glow(b,0);if(evicted)report(b,"evicted")}
  const timer=timers.current.get(id);if(timer)clearTimeout(timer);
  timers.current.delete(id);engineRef.current?.removeEffects(id);
  bursts.current=bursts.current.filter(b=>b.event.id!==id);
  setCards(previous=>previous.filter(c=>c.event.id!==id));sync();
 };
 const ignite=(id:string)=>{
  const b=bursts.current.find(b=>b.event.id===id);if(!b||b.phase==="burst")return;
  b.phase="burst";b.burstAt=performance.now();
  const hex=engineRef.current?.palettes[b.color].hex??"#ce7aff";
  setCards(previous=>[...previous.filter(c=>c.event.id!==id),{event:b.event,color:hex}]);
  report(b,"displayed");glow(b,1);sync();
  timers.current.set(id,setTimeout(()=>{
   setCards(previous=>previous.filter(c=>c.event.id!==id));
   const cur=bursts.current.find((x:Burst)=>x.event.id===id);
   if(cur&&(!cur.boost||!cur.boost.alive))remove(id);
  },cfg.current.supernova.detailMs));
 };
 const igniteRef=useRef(ignite);igniteRef.current=ignite;
 const removeRef=useRef(remove);removeRef.current=remove;
 const updateMacroStage=(event:BurstEvent)=>{
  const key=event.meteor_id||event.id;
  if(!key||!event.stage)return;
  macroStages.current.set(key,{stage:event.stage,reason:event.reason});
  const liveBurst=bursts.current.find(b=>(b.event.meteor_id||b.event.id)===key);
  if(liveBurst){
   liveBurst.event={...liveBurst.event,stage:event.stage,reason:event.reason,candidate_id:event.candidate_id??liveBurst.event.candidate_id};
   setCards(previous=>previous.map(c=>(c.event.meteor_id||c.event.id)===key?{...c,event:liveBurst.event}:c));
  }
 };
 const enqueue=(event:BurstEvent)=>{
  if(event.kind==="macro_stage"){updateMacroStage(event);return;}
  const canonicalKey=event.meteor_id||event.id;
  if(seen.current.has(canonicalKey))return;seen.current.add(canonicalKey);
  if(seen.current.size>4096)seen.current.delete(seen.current.values().next().value!);
  const knownStage=event.meteor_id?macroStages.current.get(event.meteor_id):undefined;
  const normalizedEvent:BurstEvent=knownStage?{...event,id:canonicalKey,stage:knownStage.stage,reason:knownStage.reason}:{...event,id:canonicalKey};
  const engine=engineRef.current,box=canvasRef.current?.getBoundingClientRect();
  const age=Date.now()-Date.parse(normalizedEvent.occurred_at);
  if(!engine||!box||!pool.current.length||!Number.isFinite(age)||age < -15000||age>60000||document.hidden)return;
  const limit=Math.min(2,cfg.current.orbital.maxConcurrentMeteors);
  while(bursts.current.length>=limit)remove(bursts.current[0].event.id,true);
  const minProg=cfg.current.orbital.boostJourneyMin??0.10;
  const maxProg=cfg.current.orbital.boostJourneyMax??0.20;
  const inRange=pool.current.filter((m:SkyMeteor)=>m.x>=0&&m.y>=0&&!bursts.current.some((b:Burst)=>b.target===m)&&(()=>{
   const p=engine.journeyProgress(m);
   return p>=minProg&&p<=maxProg;
  })());
  let target=inRange[Math.floor(Math.random()*inRange.length)];
  if(!target){
   const candidate=pool.current.find((m:SkyMeteor)=>!bursts.current.some((b:Burst)=>b.target===m));
   if(candidate){
    engine.resetEarly(candidate);
    const startProg=minProg+Math.random()*(maxProg-minProg)*0.5;
    const advance=candidate.totalJourney*startProg;
    candidate.x+=Math.cos(candidate.angle)*advance;
    candidate.y+=Math.sin(candidate.angle)*advance;
    target=candidate;
   }else{target=pool.current[0]}
  }
  const kind=normalizedEvent.kind??(normalizedEvent.label==="NEWS"?"news":"signal");
  const source=document.querySelector(kind==="news"?".lc-news-panel":kind==="regime"?".lc-dynamics":".lc-wall-panel")?.getBoundingClientRect();
  const color=Math.floor(Math.random()*engine.palettes.length);
  const flyer=engine.createSky();flyer.color=engine.palettes[color].rgb;
  const b:Burst={event:normalizedEvent,target,flyer,boost:null,color,phase:"flight",startedAt:performance.now(),burstAt:0,
   fromX:source?source.left+source.width*.5:box.right,fromY:source?source.top+source.height*.5:box.top};
  bursts.current.push(b);sync();
  if(cfg.current.effects.reducedMotion==="always"||matchMedia("(prefers-reduced-motion: reduce)").matches&&cfg.current.effects.reducedMotion==="system")ignite(normalizedEvent.id);
 };
 const enqueueRef=useRef(enqueue);enqueueRef.current=enqueue;
 const updateStageRef=useRef(updateMacroStage);updateStageRef.current=updateMacroStage;

 useEffect(()=>{
  const onMacro=(e:Event)=>{
   const detail=(e as CustomEvent<BurstEvent>).detail;
   if(!detail||typeof detail.id!=="string")return;
   if(detail.kind==="macro_stage")updateStageRef.current(detail);
   else enqueueRef.current(detail);
  };
  window.addEventListener("forex-ai:macro-meteor",onMacro);
  return()=>window.removeEventListener("forex-ai:macro-meteor",onMacro);
 },[]);

 useEffect(()=>{
  for(const node of nodes){
   const key="broker:"+node.id+":"+node.kind;
   if(!nodeReady.current){seen.current.add(key);continue}
   if(node.kind==="position"&&node.provenance==="BROKER_CONFIRMED_FILL")enqueueRef.current({
    id:key,symbol:node.symbol,label:node.side??"POSITION",verdict:"FILLED",confidence:null,occurred_at:node.occurred_at});
  }nodeReady.current=true;
 },[nodes]);
 useEffect(()=>{
  let stopped=false,busy=false;let request:AbortController|null=null;
  const poll=async()=>{
   if(stopped||busy)return;busy=true;
   const ctrl=new AbortController();request=ctrl;
   const timeout=setTimeout(()=>ctrl.abort(),4000);
   try{
    const response=await fetch("/api/research-events?since="+(cursor.current??0),{cache:"no-store",signal:ctrl.signal});
    if(!response.ok)throw Error("EVENT_FEED_UNAVAILABLE");
    const data=await response.json();
    if(!stopped&&data.source==="forex_ai_research_events"&&Array.isArray(data.events)){
     if(cursor.current!=null)for(const event of data.events)enqueueRef.current(event);
     cursor.current=typeof data.cursor==="number"?data.cursor:cursor.current;
    }
   }catch{}finally{clearTimeout(timeout);request=null;busy=false}
  };
  void poll();const timer=setInterval(()=>void poll(),config.supernova.pollMs);
  return()=>{stopped=true;request?.abort();clearInterval(timer)};
 },[config.supernova.pollMs]);

 useEffect(()=>{
  const canvas=canvasRef.current,overlay=overlayRef.current;
  const ctx=canvas?.getContext("2d"),flight=overlay?.getContext("2d");
  if(!canvas||!overlay||!ctx||!flight)return;
  const engine=createMeteorEngine(id=>igniteRef.current(id),cfg.current.orbital.backgroundStars);
  engineRef.current=engine;
  let raf=0,last=0,lastPaint=0,lastGlow=0,accumulator=0;
  const resize=()=>{
   const box=canvas.getBoundingClientRect(),previous=size.current;
   const w=Math.max(1,box.width),h=Math.max(1,box.height);
   const dpr=Math.min(cfg.current.orbital.maxDpr,devicePixelRatio||1);
   canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);ctx.setTransform(dpr,0,0,dpr,0,0);
   overlay.width=Math.round(innerWidth*dpr);overlay.height=Math.round(innerHeight*dpr);flight.setTransform(dpr,0,0,dpr,0,0);
   engine.resize(w,h);
   if(!pool.current.length)pool.current=Array.from({length:cfg.current.orbital.minStars},()=>engine.createSky(true));
   else for(const meteor of pool.current){meteor.x=meteor.x/previous.w*w;meteor.y=meteor.y/previous.h*h}
   size.current={w,h};
  };
  const frame=(time:number)=>{
   raf=requestAnimationFrame(frame);if(document.hidden){last=0;return}
   const options=cfg.current;
   engine.configure({glow:options.effects.enableGlow,flare:options.effects.enableFlare,
    glowIntensity:options.orbital.meteor.glowIntensity,flareIntensity:options.orbital.meteor.flareIntensity,
    tailWidth:options.orbital.meteor.tailWidth,tailLength:options.orbital.meteor.tailLength});
   engine.setStarCount(options.orbital.backgroundStars);
   while(bursts.current.length>Math.min(2,options.orbital.maxConcurrentMeteors)){
    removeRef.current(bursts.current[0].event.id,true);
   }
   const reduced=options.effects.reducedMotion==="always"||(options.effects.reducedMotion==="system"&&matchMedia("(prefers-reduced-motion: reduce)").matches);
   if(reduced)for(const b of bursts.current)if(b.phase!=="burst")igniteRef.current(b.event.id);
   const elapsed=last?Math.min(100,time-last):1000/60;last=time;
   accumulator+=reduced?0:elapsed;
   const count=options.orbital.minStars;
   while(pool.current.length<count)pool.current.push(engine.createSky(true));
   if(pool.current.length>count){const reserved=new Set(bursts.current.map(b=>b.target));pool.current=pool.current.filter((m,i)=>i<count||reserved.has(m))}
   while(accumulator>=1000/60){
    accumulator-=1000/60;
    for(const meteor of pool.current)if(!bursts.current.some((b:Burst)=>b.boost&&b.target===meteor))meteor.update();
    engine.tickEffects();
    for(const b of [...bursts.current])if(b.boost){
     engine.updateBoost(b.boost,b.event.id);
     if(!b.boost.alive&&!cardsRef.current.has(b.event.id)&&engine.effectAlpha(b.event.id)<=.01)removeRef.current(b.event.id);
    }
   }
   if(time-lastGlow>=100){lastGlow=time;for(const b of bursts.current)if(b.boost?.hasBoosted)glow(b,engine.effectAlpha(b.event.id))}
   if(time-lastPaint<1000/options.orbital.targetFPS)return;lastPaint=time;
   const {w,h}=size.current;
   ctx.clearRect(0,0,w,h);flight.clearRect(0,0,innerWidth,innerHeight);
   engine.drawBackground(ctx,!reduced);
   ctx.globalCompositeOperation="lighter";
   for(const meteor of pool.current)if(!bursts.current.some(b=>b.boost&&b.target===meteor))engine.drawMeteor(meteor,ctx);
   const box=canvas.getBoundingClientRect();
   for(const b of bursts.current){
    if(b.phase==="flight"){
     const duration=Math.min(380,options.orbital.meteor.durationMs);
     const p=Math.min(1,(time-b.startedAt)/duration),u=1-p;
     const endX=box.left+b.target.x,endY=box.top+b.target.y;
     const cx=(b.fromX+endX)/2,cy=Math.min(b.fromY,endY)-45;
     b.flyer.x=u*u*b.fromX+2*u*p*cx+p*p*endX;
     b.flyer.y=u*u*b.fromY+2*u*p*cy+p*p*endY;
     b.flyer.angle=Math.atan2(2*u*(cy-b.fromY)+2*p*(endY-cy),2*u*(cx-b.fromX)+2*p*(endX-cx));
     flight.globalCompositeOperation="lighter";engine.drawMeteor(b.flyer,flight);
     if(p>=1){
      b.phase="boost";
      const targetProg=Math.max(0.10,Math.min(0.20,engine.journeyProgress(b.target)));
      b.boost=engine.createBoost(b.color,b.event.id,b.target,targetProg,true);
      igniteRef.current(b.event.id);
      sync();
     }
    }
    if(b.boost)engine.drawMeteor(b.boost,ctx);
   }
   engine.drawEffects(ctx);
   ctx.globalCompositeOperation="source-over";flight.globalCompositeOperation="source-over";
  };
  resize();const observer=new ResizeObserver(resize);observer.observe(canvas);
  window.addEventListener("resize",resize);
  const visibility=()=>{last=0;if(document.hidden)for(const b of [...bursts.current])removeRef.current(b.event.id,true)};
  document.addEventListener("visibilitychange",visibility);
  raf=requestAnimationFrame(frame);
  return()=>{
   cancelAnimationFrame(raf);observer.disconnect();window.removeEventListener("resize",resize);
   document.removeEventListener("visibilitychange",visibility);
   for(const timer of timers.current.values())clearTimeout(timer);timers.current.clear();
   engineRef.current=null;bursts.current=[];pool.current=[];flight.clearRect(0,0,innerWidth,innerHeight);
  };
 },[]);
 useEffect(()=>{window.dispatchEvent(new Event("resize"))},[config.orbital.maxDpr]);
 return <div className="lc-orbital lc-meteor-rain" role="img" aria-label={`Continuous meteor rain with ${config.orbital.minStars} display points`}>
  <canvas ref={canvasRef} className="lc-orbital-canvas" data-active-events={active.length} data-renderer="Muasaobang-original"/>
  {createPortal(<canvas ref={overlayRef} className="lc-ingress-canvas" aria-hidden="true" data-flight-count={active.filter(e=>e.phase==="flight").length}/>,document.body)}
  <div className="lc-supernova-stack">{cards.map(({event,color})=><aside key={event.id} data-event-id={event.id} data-macro-flow={event.macro_flow_id||undefined} className="lc-supernova-card" style={{borderRightColor:color}} role="status" aria-label="Supernova event">
   <strong>{canonicalSymbol(event.symbol)} · {event.label}</strong>
   <span>{event.verdict}{event.confidence!=null?" · "+Math.round(event.confidence*100)+"%":""}</span>
   {event.stage&&<small className="lc-supernova-stage">{event.stage.replaceAll("_"," ")}</small>}
  </aside>)}</div>
 </div>;
}
