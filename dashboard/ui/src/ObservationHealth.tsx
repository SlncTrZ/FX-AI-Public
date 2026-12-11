import {useEffect,useState} from "react";
import {fetchData} from "./http";
import {ownerErrorCode,ownerMessage} from "./owner-messages";
type Health={status:string;worker_liveness:string;missed:Record<string,number>;d3?:Record<string,number>;decision?:Record<string,number>;jobs:Record<string,number>};
export function ObservationHealth(){
 const [health,setHealth]=useState<Health|null>(null);
 const [loadError,setLoadError]=useState<unknown>(null);
 useEffect(()=>{
  let active=true;
  const poll=async()=>{
   try{
    const next=await fetchData<Health>("/api/observation-health");
    if(!next||typeof next.status!=="string")throw Error("OBSERVATION_HEALTH_RESPONSE_INVALID");
    if(active){setHealth(next);setLoadError(null);}
   }catch(error){
    if(active){setHealth(null);setLoadError(ownerErrorCode(error)?error:"OBSERVATION_HEALTH_UNAVAILABLE");}
   }
  };
  void poll();
  const id=setInterval(poll,10000);
  return()=>{active=false;clearInterval(id);};
 },[]);
 const decisionMap=health?.decision??health?.d3;
 const queued=decisionMap?.QUEUED??"—";
 const issue=loadError??(health?.status==="UNAVAILABLE"?"OBSERVATION_HEALTH_UNAVAILABLE":null);
 return <span title="Journal counts only. Simulated missed outcomes are not broker PnL. Worker liveness is not inferred from counts.">
  OBS <span title={ownerErrorCode(issue)}>{issue?ownerMessage(issue,"Không đọc được trạng thái quan sát."):health?.status??"Đang tải"}</span>
  {" · "}MISSED OPEN {health?.missed?.OPEN_SIMULATED??"—"} · D3 QUEUED {queued} · DEAD {health?.jobs?.DEAD??"—"} · WORKER {health?.worker_liveness??"UNKNOWN"}
 </span>;
}
