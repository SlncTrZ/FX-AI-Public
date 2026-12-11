import type {Quote} from "./types";
export const VIOLET=["#a200ff","#b83dff","#ce7aff","#db9dff","#eac6ff"] as const;
// Display-only microstructure measurements from broker ticks, never entry indicators.
export const FEATURES=["mid","return","range","pressure","mean distance","momentum","volatility","spread","spread change","acceleration","up moves","down moves","range position","cadence"] as const;
export function tickFeatures(input:Quote[],window:number):number[]|null{
 const q=input.slice(-window).filter(x=>Number.isFinite(x.bid)&&Number.isFinite(x.ask)&&x.bid>0&&x.ask>=x.bid);
 if(q.length<4)return null;
 const p=q.map(x=>(x.bid+x.ask)/2),last=p.at(-1)!,prev=p.at(-2)!,mean=p.reduce((a,b)=>a+b,0)/p.length;
 const r=p.slice(1).map((v,i)=>(v-p[i])/p[i]),hi=Math.max(...p),lo=Math.min(...p),sum=r.reduce((a,b)=>a+b,0);
 const abs=r.reduce((a,b)=>a+Math.abs(b),0),vol=Math.sqrt(r.reduce((a,b)=>a+b*b,0)/r.length);
 const latest=q.at(-1)!,before=q.at(-2)!;
 return [last,(last-prev)/prev,(hi-lo)/mean,abs?sum/abs:0,(last-mean)/mean,
 (last-p[0])/p[0],vol,(latest.ask-latest.bid)/last,
 ((latest.ask-latest.bid)-(before.ask-before.bid))/last,
 r.at(-1)!-(r.at(-2)??0),r.filter(v=>v>0).length/r.length,
 r.filter(v=>v<0).length/r.length,hi>lo?(last-lo)/(hi-lo):.5,
 Math.max(0,latest.broker_time_ms-before.broker_time_ms)];
}
export function colorDelta(current:number,previous:number,scale:number){
 const delta=current-previous;
 if(!Number.isFinite(delta)||Math.abs(delta)<1e-12)return VIOLET[2];
 const strength=Math.abs(delta)/Math.max(Math.abs(scale),1e-12);
 return VIOLET[delta>0?(strength>=.5?4:3):(strength>=.5?0:1)];
}
export function matrixCells(history:Quote[],window:number){
 const current=tickFeatures(history,window),previous=tickFeatures(history.slice(0,-1),window);
 if(!current||!previous)return FEATURES.map(name=>({name,value:null,color:"#21102c"}));
 return current.map((value,i)=>({name:FEATURES[i],value,
  color:colorDelta(value,previous[i],i===0?Math.max(current[6]*current[0],current[7]*current[0]):Math.max(Math.abs(current[i]),Math.abs(previous[i])))}));
}
