import {useEffect,useState} from "react";
export interface UIConfig {
 version:1; reloadMs:number;
 orbital:{minStars:number;maxStars:number;targetFPS:number;maxConcurrentMeteors:number;dustRatio:number;backgroundStars:number;maxDpr:number;boostJourneyMin:number;boostJourneyMax:number;
  meteor:{tailLength:number;tailWidth:number;glowIntensity:number;flareIntensity:number;durationMs:number};
  signalStar:{spawnDurationMs:number;igniteIntensity:number}};
 dynamics:{tweenMs:number;blinkOnMs:number;blinkOffMs:number};
 layout:{controlColumnPx:number;baseFontPx:number;headerFontPx:number;historyLimit:number;strategyPollMs:number;ackPollMs:number;ackWarningMs:number};
 supernova:{pollMs:number;detailMs:number;durationSeconds:number};
 marketStream:{autoRotate:boolean;rotateMs:number};
 signalMatrix:{pollMs:number;compact:boolean;showResearchProxy:boolean;paintMs:number;cellPx:number;gapPx:number};
 news:{pollMs:number;maxVisibleItems:number;meteorThreshold:number};
 effects:{reducedMotion:"system"|"always"|"never";enableGlow:boolean;enableFlare:boolean;rankingGlowIntensity:number;historyGlowIntensity:number};
}
export const DEFAULT_UI_CONFIG: Readonly<UIConfig>={"version":1,"reloadMs":2000,"orbital":{"minStars":100,"maxStars":100,"targetFPS":60,"maxConcurrentMeteors":2,"dustRatio":0,"meteor":{"tailLength":160,"tailWidth":3,"glowIntensity":1.4,"flareIntensity":1.6,"durationMs":650},"signalStar":{"spawnDurationMs":650,"igniteIntensity":1.5},"backgroundStars":150,"maxDpr":2,"boostJourneyMin":0.1,"boostJourneyMax":0.2},"signalMatrix":{"pollMs":5000,"compact":true,"showResearchProxy":true,"paintMs":120,"cellPx":16,"gapPx":4},"news":{"pollMs":5000,"maxVisibleItems":24,"meteorThreshold":0.5},"effects":{"reducedMotion":"system","enableGlow":true,"enableFlare":true,"rankingGlowIntensity":1,"historyGlowIntensity":1.5},"marketStream":{"autoRotate":true,"rotateMs":2000},"supernova":{"pollMs":1000,"detailMs":2000,"durationSeconds":1.8},"dynamics":{"tweenMs":350,"blinkOnMs":500,"blinkOffMs":500},"layout":{"controlColumnPx":320,"baseFontPx":13,"headerFontPx":15,"historyLimit":100,"strategyPollMs":2000,"ackPollMs":250,"ackWarningMs":10000}};
export const UI_CONFIG_URL="/assets/configUI.json";
const record=(v:unknown):v is Record<string,unknown>=>v!=null&&typeof v==="object"&&!Array.isArray(v);
const between=(v:unknown,min:number,max:number,integer=false):v is number=>
 typeof v==="number"&&Number.isFinite(v)&&v>=min&&v<=max&&(!integer||Number.isInteger(v));
export function parseUIConfig(raw:unknown):UIConfig|null {
 if(!record(raw)||raw.version!==1||!between(raw.reloadMs,2000,60000,true))return null;
 const o=raw.orbital,m=raw.signalMatrix,n=raw.news,e=raw.effects;
 const rotation=raw.marketStream??DEFAULT_UI_CONFIG.marketStream;
 const nova=raw.supernova??DEFAULT_UI_CONFIG.supernova;
 const dynamics=raw.dynamics??DEFAULT_UI_CONFIG.dynamics;
 const layout=raw.layout??DEFAULT_UI_CONFIG.layout;
 if(!record(dynamics)||!between(dynamics.tweenMs,80,1500,true)||!between(dynamics.blinkOnMs,100,2000,true)||!between(dynamics.blinkOffMs,100,2000,true))return null;
 if(!record(layout)||!between(layout.controlColumnPx,300,420,true)||!between(layout.baseFontPx,11,18,true)||!between(layout.headerFontPx,12,22,true)||!between(layout.historyLimit,10,300,true)||!between(layout.strategyPollMs,1000,10000,true))return null;
 if(!record(nova)||!between(nova.pollMs,500,10000,true)||!between(nova.detailMs,1000,10000,true)||!between(nova.durationSeconds,.5,5))return null;
 if(!record(rotation)||typeof rotation.autoRotate!=="boolean"||!between(rotation.rotateMs,1000,60000,true))return null;
 if(!record(o)||!record(m)||!record(n)||!record(e))return null;
 const paint=m.paintMs??DEFAULT_UI_CONFIG.signalMatrix.paintMs;
 const cell=m.cellPx??DEFAULT_UI_CONFIG.signalMatrix.cellPx;
 const gap=m.gapPx??DEFAULT_UI_CONFIG.signalMatrix.gapPx;
 const threshold=n.meteorThreshold??DEFAULT_UI_CONFIG.news.meteorThreshold;
 if(!between(paint,80,1000,true)||!between(cell,12,20,true)||!between(gap,2,6,true)||!between(threshold,0,1))return null;
 const backgroundStars=o.backgroundStars??DEFAULT_UI_CONFIG.orbital.backgroundStars;
 const maxDpr=o.maxDpr??DEFAULT_UI_CONFIG.orbital.maxDpr;
 if(!between(backgroundStars,0,600,true)||!between(maxDpr,1,3))return null;
 const boostJourneyMin=o.boostJourneyMin??DEFAULT_UI_CONFIG.orbital.boostJourneyMin;
 const boostJourneyMax=o.boostJourneyMax??DEFAULT_UI_CONFIG.orbital.boostJourneyMax;
 const ackPollMs=layout.ackPollMs??DEFAULT_UI_CONFIG.layout.ackPollMs;
 const ackWarningMs=layout.ackWarningMs??DEFAULT_UI_CONFIG.layout.ackWarningMs;
 const rankingGlowIntensity=e.rankingGlowIntensity??DEFAULT_UI_CONFIG.effects.rankingGlowIntensity;
 const historyGlowIntensity=e.historyGlowIntensity??DEFAULT_UI_CONFIG.effects.historyGlowIntensity;
 if(!between(boostJourneyMin,.01,.4)||!between(boostJourneyMax,.01,.4)||boostJourneyMax<boostJourneyMin||
  !between(ackPollMs,100,2000,true)||!between(ackWarningMs,2000,60000,true)||
  !between(rankingGlowIntensity,0,3)||!between(historyGlowIntensity,0,3))return null;
 const meteor=o.meteor,star=o.signalStar;
 if(!record(meteor)||!record(star))return null;
 if(!between(o.minStars,30,1200,true)||!between(o.maxStars,30,1200,true)||o.maxStars<o.minStars||
  !between(o.targetFPS,10,60,true)||!between(o.maxConcurrentMeteors,1,16,true)||!between(o.dustRatio,0,.6)||
  !between(meteor.tailLength,40,320)||!between(meteor.tailWidth,1,10)||
  !between(meteor.glowIntensity,0,3)||!between(meteor.flareIntensity,0,3)||
  !between(meteor.durationMs,350,2500,true)||
  !between(star.spawnDurationMs,200,2000,true)||!between(star.igniteIntensity,0,3)||
  !between(m.pollMs,2000,60000,true)||typeof m.compact!=="boolean"||typeof m.showResearchProxy!=="boolean"||
  !between(n.pollMs,2000,60000,true)||!between(n.maxVisibleItems,4,72,true)||
  !["system","always","never"].includes(String(e.reducedMotion))||
  typeof e.enableGlow!=="boolean"||typeof e.enableFlare!=="boolean")return null;
 return {version:1,reloadMs:raw.reloadMs,
  dynamics:{tweenMs:dynamics.tweenMs,blinkOnMs:dynamics.blinkOnMs,blinkOffMs:dynamics.blinkOffMs},
  layout:{ackPollMs,ackWarningMs,controlColumnPx:layout.controlColumnPx,baseFontPx:layout.baseFontPx,headerFontPx:layout.headerFontPx,historyLimit:layout.historyLimit,strategyPollMs:layout.strategyPollMs},supernova:{pollMs:nova.pollMs,detailMs:nova.detailMs,durationSeconds:nova.durationSeconds},marketStream:{autoRotate:rotation.autoRotate,rotateMs:rotation.rotateMs},
  orbital:{boostJourneyMin,boostJourneyMax,backgroundStars,maxDpr,minStars:o.minStars,maxStars:o.maxStars,targetFPS:o.targetFPS,
   maxConcurrentMeteors:o.maxConcurrentMeteors,dustRatio:o.dustRatio,
   meteor:{tailLength:meteor.tailLength,tailWidth:meteor.tailWidth,
    glowIntensity:meteor.glowIntensity,flareIntensity:meteor.flareIntensity,durationMs:meteor.durationMs},
   signalStar:{spawnDurationMs:star.spawnDurationMs,igniteIntensity:star.igniteIntensity}},
  signalMatrix:{pollMs:m.pollMs,compact:m.compact,showResearchProxy:m.showResearchProxy,paintMs:paint,cellPx:cell,gapPx:gap},
  news:{pollMs:n.pollMs,maxVisibleItems:n.maxVisibleItems,meteorThreshold:threshold},
  effects:{reducedMotion:e.reducedMotion as UIConfig["effects"]["reducedMotion"],
   enableGlow:e.enableGlow,enableFlare:e.enableFlare,rankingGlowIntensity,historyGlowIntensity}};
}
export function useUIConfig(){
 const [config,setConfig]=useState<UIConfig>(DEFAULT_UI_CONFIG);
 const [status,setStatus]=useState<"DEFAULT"|"READY"|"INVALID_OR_UNAVAILABLE">("DEFAULT");
 useEffect(()=>{
  let stopped=false,busy=false,request:AbortController|null=null;
  const poll=async()=>{
   if(stopped||busy)return;
   busy=true;
   const ctrl=new AbortController();request=ctrl;
   const deadline=window.setTimeout(()=>ctrl.abort(),1700);
   try{
    const response=await fetch(UI_CONFIG_URL,{cache:"no-store",signal:ctrl.signal,credentials:"same-origin"});
    if(!response.ok)throw new Error("CONFIG_UNAVAILABLE");
    const raw:unknown=await response.json();
    const valid=parseUIConfig(raw);
    if(!valid)throw new Error("INVALID_CONFIG");
    if(!stopped){setConfig(previous=>JSON.stringify(previous)===JSON.stringify(valid)?previous:valid);setStatus("READY");}
   }catch{if(!stopped)setStatus("INVALID_OR_UNAVAILABLE")} // Retain last known good config, never mutate control state.
   finally{window.clearTimeout(deadline);request=null;busy=false;}
  };
  void poll();
  const interval=window.setInterval(()=>void poll(),config.reloadMs);
  return()=>{stopped=true;request?.abort();window.clearInterval(interval)};
 },[config.reloadMs]);
 return {config,status};
}
