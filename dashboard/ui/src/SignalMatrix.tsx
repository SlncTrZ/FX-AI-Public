import {useEffect,useMemo,useRef,useState} from "react";
import {canonicalSymbol} from "./symbol-contract.mjs";
import {isolateMatrixInputsByAsset} from "./instance-truth";
import type {Quote} from "./types";
import type {UIConfig} from "./ui-config";
import {matrixCells,VIOLET} from "./live-matrix";
import {approachLevel} from "./presentation";
import {sourceTickFresh,tickContinuous} from "./tick-continuity";
export function SignalMatrix({liveTicks,histories={},clock: _clock,stream,config,tickLiveBySymbol,symbols}:{
 liveTicks:Record<string,Quote|null>;histories?:Record<string,Quote[]>;clock?:number;stream:string;config:UIConfig["signalMatrix"];tickLiveBySymbol?:Record<string,boolean>;symbols?:string[];
}){
 const matrixSymbols=useMemo(()=>[...new Set((symbols??[...Object.keys(histories),...Object.keys(liveTicks)]).map(canonicalSymbol))],[symbols,histories,liveTicks]);
 const isolatedBySymbol=useMemo(()=>Object.fromEntries(
  matrixSymbols.map(symbol=>[symbol,isolateMatrixInputsByAsset(symbol,histories,liveTicks)])
 ),[histories,liveTicks,matrixSymbols]);
 const standaloneReceipts=useRef<Record<string,{id:number;at:number}>>({});
 const nowMono=typeof performance!=="undefined"?performance.now():Date.now();
 for(const symbol of matrixSymbols){
  const t=isolatedBySymbol[symbol]?.tick;
  if(t&&standaloneReceipts.current[symbol]?.id!==t.id){
   standaloneReceipts.current[symbol]={id:t.id,at:nowMono};
  }
 }
 const isSymbolLive=(symbol:string):boolean=>{
  if(tickLiveBySymbol&&Object.prototype.hasOwnProperty.call(tickLiveBySymbol,symbol)){
   return Boolean(tickLiveBySymbol[symbol]);
  }
  const t=isolatedBySymbol[symbol]?.tick;
  if(!t)return false;
  return tickContinuous(standaloneReceipts.current[symbol]?.at,nowMono)&&sourceTickFresh(t.age_at_receive_ms,t.broker_time_ms);
 };
 const rows=useMemo(()=>matrixSymbols.flatMap(symbol=>[8,24,64,128].map(window=>({
  symbol,window,provenance:isolatedBySymbol[symbol].provenance,cells:matrixCells(isolatedBySymbol[symbol].history,window)
 }))),[isolatedBySymbol,matrixSymbols]);
 const targets=useRef(rows);targets.current=rows;
 const [levels,setLevels]=useState(()=>Array.from({length:matrixSymbols.length*4},()=>Array(14).fill(-1) as number[]));
 useEffect(()=>{
  setLevels(Array.from({length:matrixSymbols.length*4},()=>Array(14).fill(-1) as number[]));
 },[matrixSymbols.length]);
 useEffect(()=>{
  const timer=setInterval(()=>setLevels(previous=>{
   let changed=false;
   const next=previous.map((row,r)=>{
    if(!targets.current[r]) return row;
    return row.map((level,c)=>{
     const target=VIOLET.indexOf(targets.current[r].cells[c].color as typeof VIOLET[number]);
     const value=target<0?-1:level<0?target:approachLevel(level,target);
     if(value!==level)changed=true;return value;
    });
   });
   return changed?next:previous;
  }),config.paintMs);
  return()=>clearInterval(timer);
 },[config.paintMs]);
 return <section className="lc-panel lc-wall-panel lc-pulse-panel" aria-label="Live market pulse"
  style={{"--pulse-cell":config.cellPx+"px","--pulse-gap":config.gapPx+"px","--pulse-fade":Math.max(180,config.paintMs*1.5)+"ms"} as React.CSSProperties}>
  <div className="lc-panel-title"><span>03 / INDICATOR SIGNAL MATRIX</span><i className="lc-pulse-beacon" aria-label={stream}/></div>
  <div className="lc-pulse-grid" role="grid" aria-label={`${matrixSymbols.length*4} by fourteen live tick matrix`}>
   {matrixSymbols.map((groupAsset,group)=>{
    const prov=isolatedBySymbol[groupAsset]?.provenance;
    const provTitle=prov?.aliased?`${prov.canonical} · broker: ${prov.broker}`:groupAsset;
     const groupLabel=groupAsset.endsWith("USD")?groupAsset.slice(0,-3):groupAsset;
    return <div className="lc-pulse-market" role="rowgroup" aria-label={groupLabel} title={provTitle} key={groupAsset}>
     {rows.slice(group*4,group*4+4).map((row,index)=>{
      const r=group*4+index;
      return <div role="row" key={row.symbol+row.window} className={isSymbolLive(row.symbol)?"lc-pulse-row":"lc-pulse-row is-stale"}>
       {row.cells.map((cell,c)=><span role="gridcell" key={c}
        aria-label={row.symbol+" tick window "+row.window+" "+cell.name+(cell.value==null?" unavailable":" "+cell.value.toPrecision(5))}
        className="lc-pulse-cell" style={{backgroundColor:cell.value==null||levels[r]?.[c]<0?cell.color:VIOLET[levels[r]?.[c]??0]}}/>)}
      </div>;
     })}
    </div>;
   })}
  </div>
 </section>;
}
