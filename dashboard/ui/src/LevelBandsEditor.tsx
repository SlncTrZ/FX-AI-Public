/** Exact-decimal percent-to-fraction editor for strategy opt-in account Level. */
export type LevelBand = { max_level:number|null; risk_fraction:string };
export type LevelBandDraft = { max_level:string; risk_pct:string };

function shiftDecimal(raw:string, places:number):string {
 if(!/^(?:0|[1-9]\d*)(?:\.\d{1,16})?$/.test(raw))throw Error("LEVEL_DECIMAL_INVALID");
 const [whole, frac=""]=raw.split(".");
 const digits=BigInt(whole+frac);
 const scale=frac.length-places;
 if(scale<=0)return String(digits)+"0".repeat(-scale);
 const padded=String(digits).padStart(scale+1,"0");
 const fraction=padded.slice(-scale).replace(/0+$/,"");
 return padded.slice(0,-scale)+(fraction?"."+fraction:"");
}
export function fractionToPercent(raw:string):string{
 return shiftDecimal(raw,2);
}
export function percentToFraction(raw:string):string{
 const parsed=shiftDecimal(raw,-2);
 // Decimal text is exact, no floating-point division or JS toPrecision.
 if(BigInt(raw.replace(".",""))===0n||Number(raw)>100)
  throw Error("LEVEL_PERCENT_OUT_OF_RANGE");
 return parsed;
}
export function makeLevelDraft(bands:LevelBand[]):LevelBandDraft[]{
 return bands.map(item=>({
  max_level:item.max_level===null?"":String(item.max_level),
  risk_pct:fractionToPercent(item.risk_fraction),
 }));
}
export function serializeLevelDraft(draft:LevelBandDraft[]):LevelBand[]{
 if(draft.length<2||draft.length>64)throw Error("LEVEL_BANDS_INVALID");
 return draft.map((b,i)=>{
  const final=i===draft.length-1;
  if(!final&&!/^-?(?:0|[1-9]\d{0,5})$/.test(b.max_level))
   throw Error("LEVEL_BOUNDARY_INVALID");
  if(final&&b.max_level!=="")throw Error("LEVEL_LAST_BAND_MUST_BE_UNBOUNDED");
  return {max_level:final?null:Number(b.max_level),risk_fraction:percentToFraction(b.risk_pct)};
 });
}
export function LevelBandsEditor({draft,onChange,disabled}:{
 draft:LevelBandDraft[]; onChange:(next:LevelBandDraft[])=>void;disabled:boolean;
}){
 const edit=(index:number,field:keyof LevelBandDraft,value:string)=>{
  onChange(draft.map((row,i)=>i===index?{...row,[field]:value}:row));
 };
 const add=()=>{
  if(draft.length>=64)return;
  const previous=draft.at(-2);
  const last=draft.at(-1);
  const max=previous?.max_level&&Number.isSafeInteger(Number(previous.max_level))
   ?String(Number(previous.max_level)+10):"99";
  onChange([...draft.slice(0,-1),{max_level:max,risk_pct:last?.risk_pct??"0.2"},last??{max_level:"",risk_pct:"0.2"}]);
 };
 return <div className="lc-setup-levels" role="group" aria-label="LEVEL BANDS"
  title="Level bands affect only opted-in strategies, not existing positions.">
  <div className="lc-setup-level-head"><span>LEVEL ≤</span><span>RISK (%)</span></div>
  {draft.map((band,i)=><div key={i} className="lc-setup-level-row">
   {i<draft.length-1?
    <input aria-label={"Level upper bound "+(i+1)} inputMode="numeric" value={band.max_level}
     disabled={disabled} onChange={e=>edit(i,"max_level",e.target.value)}/>:
    <span className="lc-setup-level-infinite" title="Final unbounded level">∞</span>}
   <input aria-label={"Risk percent "+(i+1)} inputMode="decimal" value={band.risk_pct}
    disabled={disabled} onChange={e=>edit(i,"risk_pct",e.target.value)}/>
   {i<draft.length-1&&draft.length>2&&<button type="button" disabled={disabled}
    onClick={()=>onChange(draft.filter((_,j)=>i!==j))} aria-label={"REMOVE BAND "+(i+1)}>×</button>}
  </div>)}
  <button className="lc-setup-level-add" type="button" disabled={disabled||draft.length>=64} onClick={add}>ADD LEVEL BAND</button>
 </div>;
}
