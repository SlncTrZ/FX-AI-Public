// Shared projection for GPU and Canvas: one tilted disk, stable event identity.
export const DISK_TILT = Math.PI / 3.2;
export const CORE_RADIUS = 1.05;
export function orbitPoint(radius:number, phase:number, speed:number, seconds:number){
 const angle=phase+seconds*speed;
 return {x:Math.cos(angle)*radius,y:Math.sin(angle)*radius*Math.cos(DISK_TILT),
  z:Math.sin(angle)*radius*Math.sin(DISK_TILT)};
}
export function orbitSpeed(radius:number){return .36/Math.pow(Math.max(1.35,radius),1.5)}
