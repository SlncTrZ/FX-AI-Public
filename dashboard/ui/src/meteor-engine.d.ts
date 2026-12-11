export interface SkyMeteor {
 startX:number;startY:number;totalJourney:number;x:number;y:number;angle:number;speed:number;length:number;headSize:number;opacity:number;color:string;
 update():void;draw(context:CanvasRenderingContext2D):void;init(spread?:boolean):void;
}
export interface BoostMeteor extends Omit<SkyMeteor,"color"|"opacity"|"init"> {
 alive:boolean;hasBoosted:boolean;boostFactor:number;palette:{rgb:string;hex:string;eventId:string};
}
export interface MeteorEngine {
 configure(options:{glow:boolean;flare:boolean;glowIntensity:number;flareIntensity:number;tailWidth:number;tailLength:number}):void;
 setStarCount(count:number):void;drawMeteor(meteor:SkyMeteor|BoostMeteor,ctx:CanvasRenderingContext2D):void;
 palettes:{name:string;rgb:string;hex:string}[];
 resize(w:number,h:number):void;createSky(spread?:boolean):SkyMeteor;
 resetEarly(meteor:SkyMeteor):void;journeyProgress(meteor:SkyMeteor):number;effectAlpha(id:string):number;
 createBoost(index:number,eventId:string,start:SkyMeteor,threshold?:number,igniteImmediate?:boolean):BoostMeteor;
 updateBoost(meteor:BoostMeteor,id:string):void;tickEffects():void;
 drawBackground(ctx:CanvasRenderingContext2D,animate?:boolean):void;drawEffects(ctx:CanvasRenderingContext2D):void;
 removeEffects(id:string):void;readonly effectCount:number;
}
export function createMeteorEngine(onBoost?:(id:string)=>void,starCount?:number):MeteorEngine;
