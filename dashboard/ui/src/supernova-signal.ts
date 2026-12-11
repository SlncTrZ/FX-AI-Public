export type NovaSignal={kind?:string;passed?:number|null;total?:number|null;confidence:number|null};
export const isHighConfidenceNova=(event:NovaSignal)=>event.kind==="signal"&&event.passed===5&&event.total===5&&
 typeof event.confidence==="number"&&Number.isFinite(event.confidence)&&event.confidence>.8&&event.confidence<=1;
export const NOVA_GLOW_EVENT="forex-ai:supernova-glow";
export type NovaGlow={id:string;energy:number;color:string};
