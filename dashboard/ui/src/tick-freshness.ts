// Broker timestamps determine freshness; reconnect state is shown separately.
export function tickFresh(stamp:number|undefined,clock:number){
 return typeof stamp==="number"&&Number.isFinite(stamp)&&Number.isFinite(clock)&&clock-stamp>=-2000&&clock-stamp<15000;
}
