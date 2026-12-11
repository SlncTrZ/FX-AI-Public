import type {Quote} from "./types";
export function tickSignalState(history:Quote[],fresh:boolean):'READY'|'STALE'|'WARMING_UP'|'INVALID_QUOTES'{
 if(!fresh)return 'STALE';
 const valid=history.filter(v=>Number.isFinite(v.bid)&&Number.isFinite(v.ask)&&v.bid>0&&v.ask>=v.bid);
 if(valid.length>=2)return 'READY';
 return valid.length<history.length?'INVALID_QUOTES':'WARMING_UP';
}
export function tickDynamics(history:Quote[],fresh:boolean){
 const q=history.filter(v=>Number.isFinite(v.bid)&&Number.isFinite(v.ask)&&v.bid>0&&v.ask>=v.bid);
 if(!fresh||q.length<2)return {bull:null,momentum:null,volatility:null};
 const prices=q.map(v=>(v.bid+v.ask)/2),net=prices.at(-1)!-prices[0];
 const path=prices.slice(1).reduce((sum,p,i)=>sum+Math.abs(p-prices[i]),0);
 const bull=path?Math.max(-1,Math.min(1,net/path)):0,last=q.at(-1)!;
 const spread=last.ask-last.bid;
 return {bull,momentum:Math.abs(bull),volatility:spread>0?Math.min(1,(Math.max(...prices)-Math.min(...prices))/(10*spread)):null};
}
