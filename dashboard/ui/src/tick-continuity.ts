// Presentation continuity + server-measured source freshness; never used to authorize broker execution.
export const TICK_SILENCE_MS = 10_000;
export const SOURCE_TICK_MAX_AGE_MS = 15_000;

export function tickContinuous(lastReceived:number|undefined,now:number){
 return typeof lastReceived==='number'&&Number.isFinite(lastReceived)&&Number.isFinite(now)&&now>=lastReceived&&now-lastReceived<TICK_SILENCE_MS;
}

export function sourceTickFresh(ageAtReceiveMs:number|null|undefined,brokerTimeMs?:number|null){
 if(brokerTimeMs!=null&&(!Number.isFinite(brokerTimeMs)||brokerTimeMs<=0))return false;
 if(typeof ageAtReceiveMs!=='number'||!Number.isFinite(ageAtReceiveMs))return false;
 return ageAtReceiveMs>=-2_000&&ageAtReceiveMs<=SOURCE_TICK_MAX_AGE_MS;
}

export function twoLayerTickLive(
 lastReceivedMonotonic:number|undefined,
 nowMonotonic:number,
 ageAtReceiveMs:number|null|undefined,
 brokerTimeMs?:number|null,
){
 return tickContinuous(lastReceivedMonotonic,nowMonotonic)&&sourceTickFresh(ageAtReceiveMs,brokerTimeMs);
}

export function snapshotReceipt(receivedMs:number,serverNow:number,localNow:number){
 if(!Number.isFinite(receivedMs)||!Number.isFinite(serverNow)||receivedMs>serverNow)return undefined;
 return localNow-Math.max(0,serverNow-receivedMs);
}

/** A broker tick-history READ_ERROR must never be rendered as a live indicator. */
export function tickLiveWithHistory(baseLive:boolean,historyState?:string|null){
 return baseLive&&historyState!=="READ_ERROR";
}
