import {useEffect,useState} from "react";
import {fetchData} from "./http";
type Health={status:string;worker_liveness:string;missed:Record<string,number>;d3?:Record<string,number>;decision?:Record<string,number>;jobs:Record<string,number>};
export function ObservationHealth(){
 const [health,setHealth]=useState<Health|null>(null);
 useEffect(()=>{let active=true;const poll=async()=>{try{const h=await fetchData<Health>("/api/observation-health");if(active)setHealth(h);}catch{if(active)setHealth(null);}};void poll();const id=setInterval(poll,10000);return()=>{active=false;clearInterval(id);};},[]);
 const decisionMap=health?.decision??health?.d3;
 const queued=decisionMap?.QUEUED??"—";
 return <span title="Journal counts only. Simulated missed outcomes are not broker PnL. Worker liveness is not inferred from counts.">
 OBS {health?.status??"UNAVAILABLE"} · MISSED OPEN {health?.missed?.OPEN_SIMULATED??"—"} · D3 QUEUED {queued} · DEAD {health?.jobs?.DEAD??"—"} · WORKER {health?.worker_liveness??"UNKNOWN"}
 </span>;
}
