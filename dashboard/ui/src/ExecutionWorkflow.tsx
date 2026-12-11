import {Fragment,useEffect,useState} from "react";
import {operatorRequestError} from "./http";
import {OwnerErrorNotice} from "./OwnerErrorNotice";
import {ownerErrorCode,ownerMessage} from "./owner-messages";
import {TITLES} from "./StrategyControls";
import type {MacroFlowProjection} from "./types";
import {canonicalSymbol} from "./symbol-contract.mjs";
const strategyTitle=(id:string)=>TITLES[id]??id.replace(/_/g,' ').replace(/\b\w/g,c=>c.toUpperCase());

type Stage={id:string;label:string;status:"passed"|"blocked"|"unknown"};
type ConfidencePoint={candidate_id:string;strategy_id:string;symbol:string;side?:string|null;generated_at_utc:string;confidence:number|null;threshold:number|null;decision:string;assessment_status?:'NOT_ASSESSED'|'PENDING'|'COMPLETED'|'UNAVAILABLE';reason?:string|null;model_name?:string|null;assessed_at_utc?:string|null;macro?:MacroFlowProjection|null};
type ReplayWorker={worker:string;heartbeat_utc:string|null;cursor_symbols:number};
type PriceNormalization={changed:true;tick_size:string;raw_stop_loss:string;normalized_stop_loss:string;raw_take_profit:string;normalized_take_profit:string};
type WorkflowProjection=Pick<Workflow,'candidate'|'stages'|'ai'|'send_observed'|'broker_fill_confirmed'|'admission_reason'|'risk_reasons'|'macro_flow'>;
type Workflow={candidates_by_id?:Record<string,WorkflowProjection>;price_normalization?:PriceNormalization|null;shadow_replay?:ReplayWorker;observation_worker?:{worker:string;heartbeat_utc:string|null};source:string;as_of:string;status:string;candidate:null|{candidate_id:string;strategy_id:string;symbol:string;generated_at_utc:string;side?:string|null;entry?:number|null;sl?:number|null;tp?:number|null};stages:Stage[];ai:{confidence:number|null;threshold:number|null};send_observed:boolean;broker_fill_confirmed?:boolean;admission_reason?:string|null;risk_reasons?:string[];macro_flow?:MacroFlowProjection|null;confidence_history?:ConfidencePoint[]};
const labels=["START","FRESH RISK","BROKER CHECK","AI ADVISORY","EXECUTE"];
const stageIds=['start','confirm','admission','risk','queue','owner','ai','fresh','broker','execute'];
// Presentation groups only; preserve all backend guards and their unknown evidence.
const displayGroups=[['start','confirm'],['admission','risk','queue','owner','fresh'],['broker'],['ai'],['execute']];
const groupStatus=(data:WorkflowProjection|null,ids:string[]):Stage['status']=>{
 const statuses=ids.map(id=>data?.stages.find(stage=>stage.id===id)?.status??'unknown');
 return statuses.includes('blocked')?'blocked':statuses.every(status=>status==='passed')?'passed':'unknown';
};
const validWorkflow=(value:Workflow)=>value&&Array.isArray(value.stages)&&value.stages.length===stageIds.length
 &&value.stages.every((stage,index)=>stage&&stage.id===stageIds[index]&&['passed','blocked','unknown'].includes(stage.status))
 &&typeof value.send_observed==='boolean'&&value.ai&&['WAITING','REPLAY','ACCOUNT_UNAVAILABLE','TELEMETRY_UNAVAILABLE'].includes(value.status)
 &&(value.candidate===null||(['candidate_id','strategy_id','symbol','generated_at_utc'] as const).every(key=>typeof value.candidate?.[key]==='string'&&!!value.candidate[key]))
 &&(value.candidate===null||Number.isFinite(Date.parse(value.candidate.generated_at_utc)))
 &&(value.stages[9].status!=='passed'||value.send_observed===true);
const FLAP_KEYS=['symbol','side','entry','sl','tp'] as const;
type FlapKey=(typeof FLAP_KEYS)[number];
const prefersReducedMotion=()=>typeof matchMedia==='function'&&matchMedia('(prefers-reduced-motion: reduce)').matches;
const typewriterGhost=(key:FlapKey,rawValue:string|number|null|undefined,frame:number)=>{
 const text=JSON.stringify(rawValue??null);
 if(frame>=text.length)return text;
 return text.slice(0,Math.max(1,frame+1))+'▎';
};
export function ExecutionWorkflow(){
 const [data,setData]=useState<Workflow|null>(null),[cursor,setCursor]=useState(0),[available,setAvailable]=useState(false);
 const [loadError,setLoadError]=useState<unknown>(null);
 const [selectedCandidateId,setSelectedCandidateId]=useState<string|null>(null);
 const [replayKey,setReplayKey]=useState(0);
 const [flapState,setFlapState]=useState<{step:number;frame:number}>({step:-1,frame:0});
 useEffect(()=>{
  let disposed=false,busy=false;
  const poll=async()=>{
   if(busy)return;busy=true;
   try{
    const response=await fetch("/api/execution-workflow",{cache:"no-store",credentials:"same-origin",signal:AbortSignal.timeout(5000)});
     if(!response.ok)throw operatorRequestError(await response.json().catch(()=>null),response.status,"TELEMETRY_UNAVAILABLE");
     const next:Workflow=await response.json();
     const headerDate=response.headers.get("Date");
     const serverNow=headerDate?Date.parse(headerDate):Number.NaN;
     const age=(Number.isFinite(serverNow)?serverNow:Date.now())-Date.parse(next?.as_of);
     if(!validWorkflow(next)||next.source!=="execution_workflow_v1"||!Number.isFinite(age))throw Error("EXECUTION_WORKFLOW_RESPONSE_INVALID");
     if(age< -5000||age>30000)throw Error("EXECUTION_WORKFLOW_TIME_UNVERIFIED");
    if(!disposed){
     setData(previous=>{
      if(!selectedCandidateId&&previous?.candidate?.candidate_id!==next.candidate?.candidate_id)setCursor(0);
      return next;
      });
      setAvailable(true);
      setLoadError(null);
     }
    }catch(error){if(!disposed){setAvailable(false);setLoadError(ownerErrorCode(error)?error:"TELEMETRY_UNAVAILABLE");}}finally{busy=false}
  };
  void poll();const timer=setInterval(()=>void poll(),5000);
  return()=>{disposed=true;clearInterval(timer)};
 },[selectedCandidateId]);
 const selectedProj=selectedCandidateId?data?.candidates_by_id?.[selectedCandidateId]:null;
 const projection=available?(selectedCandidateId
  ?selectedProj?.candidate?.candidate_id===selectedCandidateId?selectedProj:null
  :data):null;
 const candidate=projection?.candidate??null;
 const stages=labels.map((label,index)=>({id:displayGroups[index][0],label,status:groupStatus(projection,displayGroups[index])}));
 const stop=stages.findIndex((stage:Stage,index:number)=>index>0&&index!==3&&stage.status!=="passed");
 const last=stop<0?stages.length-1:stop;
 let summaryError: {cause:unknown; message:string}|undefined;
 if (!candidate) {
  if (loadError) summaryError={cause:loadError,message:"Không đọc được dữ liệu thực thi."};
  else if (selectedCandidateId&&available) summaryError={cause:"CANDIDATE_UNAVAILABLE",message:"Không tìm thấy tín hiệu đã chọn."};
  else if (data?.status==='ACCOUNT_UNAVAILABLE') summaryError={cause:data.status,message:"Không xác minh được tài khoản giao dịch."};
  else if (data?.status==='TELEMETRY_UNAVAILABLE') summaryError={cause:data.status,message:"Không đọc được dữ liệu thực thi."};
 }
 useEffect(()=>{
  if(!candidate){setCursor(0);return}
  setCursor(0);
  const timer=setInterval(()=>setCursor(previous=>previous>=last?0:previous+1),1100);
  return()=>clearInterval(timer);
 },[candidate?.candidate_id,replayKey,last]);
 const positions=labels.map((_,index)=>({x:80,y:28+index*53}));
 const price=(v:unknown)=>typeof v==='number'&&Number.isFinite(v)&&v>0?v:null;
 const formatPrice=(v:unknown,sym?:string|null)=>{
  if(typeof v!=='number'||!Number.isFinite(v)||v<=0)return null;
  const dp=sym&&canonicalSymbol(sym)==='EURUSD'?5:3;
  return Number(v.toFixed(dp));
 };
 const displaySymbol=candidate?.symbol?canonicalSymbol(candidate.symbol):null;
 const baseCandidateJson={symbol:displaySymbol,side:['BUY','SELL'].includes(candidate?.side??'')?candidate?.side:null,entry:price(candidate?.entry),sl:formatPrice(candidate?.sl,candidate?.symbol),tp:formatPrice(candidate?.tp,candidate?.symbol)};

 useEffect(()=>{
  if(!candidate||prefersReducedMotion()){setFlapState({step:FLAP_KEYS.length,frame:0});return}
  let cancelled=false,timer:ReturnType<typeof setTimeout>|undefined;
  let step=0,frame=0;
  const charMs=35,nextKeyMs=60,holdMs=1200;
  const tick=()=>{
   if(cancelled)return;
   if(document.hidden){timer=setTimeout(tick,300);return}
   if(step<FLAP_KEYS.length){
    const key=FLAP_KEYS[step];
    const valText=JSON.stringify(baseCandidateJson[key]??null);
    setFlapState({step,frame});
    if(frame<valText.length){
     frame++;
     timer=setTimeout(tick,charMs);
    }else{
     frame=0;
     step++;
     timer=setTimeout(tick,nextKeyMs);
    }
   }else{
    setFlapState({step:FLAP_KEYS.length,frame:0});
    timer=setTimeout(()=>{
     step=0;frame=0;tick();
    },holdMs);
   }
  };
  timer=setTimeout(tick,120);
  return()=>{cancelled=true;if(timer)clearTimeout(timer)};
 },[candidate?.candidate_id,replayKey]);
 const fiber=(index:number)=>{const a=positions[index],b=positions[index+1];return a.y===b.y?`M${a.x+(b.x>a.x?65:-65)} ${a.y} L${b.x+(b.x>a.x?-65:65)} ${b.y}`:`M${a.x} ${a.y+19} C${a.x} ${a.y+27} ${b.x} ${b.y-27} ${b.x} ${b.y-19}`};
 return <div className="lc-workflow-stack"><section className="lc-panel lc-workflow" aria-label="Execution workflow" data-send-observed={String(Boolean(projection?.send_observed))} data-broker-filled={String(Boolean(projection?.broker_fill_confirmed))}>
  <div className="lc-panel-title"><span>07 / EXECUTION WORKFLOW</span></div>
   {summaryError ? <OwnerErrorNotice error={summaryError.cause} fallback={summaryError.message}/> :
    <small className="lc-workflow-summary">{candidate?`${displaySymbol} - ${strategyTitle(candidate.strategy_id)}`:available?"WAITING FOR CANDIDATE":"Đang tải dữ liệu thực thi"}</small>}
  <div className="lc-workflow-split"><svg className="lc-workflow-chart" viewBox="0 0 160 270" role="img" aria-label="Candidate execution states">
   <defs><linearGradient id="workflow-glass" x2="0.3" y2="1"><stop stopColor="#c9b8ef" stopOpacity=".24"/><stop offset=".45" stopColor="#372347" stopOpacity=".65"/><stop offset="1" stopColor="#100d20" stopOpacity=".88"/></linearGradient><marker id="workflow-direction" viewBox="0 0 6 6" refX="5" refY="3" markerWidth="4" markerHeight="4" orient="auto"><path d="M0 0 L6 3 L0 6" fill="none" stroke="#ccb0ed"/></marker></defs>
   {positions.slice(0,-1).map((_,index)=>{
    const active=!!candidate&&index<cursor&&index<last;
    return <g key={index}><path className="lc-fiber-sheath" d={fiber(index)}/><path markerEnd="url(#workflow-direction)" className={"lc-fiber"+(active?" is-lit":"")} d={fiber(index)}/></g>;
   })}
   {stages.map((stage: Stage, index: number)=>{
    const p=positions[index],observed=index<=cursor&&!!candidate;
    const status=index===4&&projection?.send_observed!==true?"unknown":stage.status;
    return <g key={stage.id} className={"lc-flow-node "+(observed?status:"waiting")+(observed&&index===cursor?" is-current":"")} transform={`translate(${p.x-65},${p.y-19})`}>
     <title>{stage.label}</title>
     <rect width="130" height="38" rx="10"/>
     <path className="lc-glass-shine" d="M12 3 H118"/>
     <circle className="lc-node-gem" cx="11" cy="19" r="5"/>
     <text className="lc-node-mark" x="11" y="22" textAnchor="middle">{observed?(status==='passed'?'✓':status==='blocked'?'×':'?'):'·'}</text>
     <text x="73" y="23" textAnchor="middle">{stage.label}</text>
    </g>;
   })}
   {candidate&&cursor>0&&<circle key={`${candidate.candidate_id}-${cursor}`} className="lc-fiber-particle" r="3" fill="#d9c6ff">
    <animateMotion dur="1s" fill="freeze" path={fiber(cursor-1)}/>
   </circle>}
  </svg><div className="lc-candidate-inspector"><small className="lc-candidate-id" title={candidate?.candidate_id??"No candidate"} data-candidate-id={candidate?.candidate_id??""}>ID · {candidate?candidate.candidate_id.slice(0,12):"—"}{selectedCandidateId&&<button type="button" onClick={()=>setSelectedCandidateId(null)} style={{background:"none",border:"1px solid rgba(0,242,254,0.5)",color:"var(--neon-cyan)",fontSize:"8px",padding:"1px 4px",borderRadius:"2px",cursor:"pointer",marginLeft:"5px"}}>LIVE</button>}</small><pre aria-label="Candidate reference prices" data-flap-step={flapState.step}>{"{\n"}{FLAP_KEYS.map((key,idx)=>{
    const rawValue=baseCandidateJson[key];
    const rawJson=JSON.stringify(rawValue);
    const isFlipping=flapState.step===idx;
    const isSettled=flapState.step>idx&&flapState.step<=FLAP_KEYS.length;
    const ghost=isFlipping?typewriterGhost(key,rawValue,flapState.frame):rawJson;
    const hasComma=idx<FLAP_KEYS.length-1;
    return <Fragment key={key}>{`  "${key}": `}<span className={"lc-flap-val"+(isFlipping?" is-flipping":isSettled?" is-settled":"")} data-flap={ghost}>{rawJson}</span>{hasComma?",\n":"\n"}</Fragment>;
   })}{"}"}</pre></div></div>

  </section><ConfidenceHistory points={available?data?.confidence_history:undefined} available={available} loadError={loadError} worker={data?.observation_worker?.worker??'UNKNOWN'} selected={selectedCandidateId} onSelect={(cid)=>{setSelectedCandidateId(cid);setReplayKey(k=>k+1);}}/></div>;
}

function ConfidenceHistory({points,available,loadError,worker,selected,onSelect}:{points:ConfidencePoint[]|undefined;available:boolean;loadError:unknown;worker:string;selected?:string|null;onSelect?:(id:string)=>void}){
 const unit=(v:unknown):v is number=>typeof v==='number'&&Number.isFinite(v)&&v>=0&&v<=1;
 const history=Array.isArray(points)?points.filter(p=>p&&typeof p.candidate_id==='string'&&typeof p.generated_at_utc==='string'&&Number.isFinite(Date.parse(p.generated_at_utc))&&typeof p.strategy_id==='string'&&typeof p.symbol==='string'):[];
 const [localSelected,setLocalSelected]=useState<string|null>(null);
 const effectiveSelected=selected!==undefined?selected:localSelected;
 const rows=history.slice(-5);
 const olderSelection=history.find(p=>p.candidate_id===effectiveSelected);
 if(olderSelection&&!rows.some(p=>p.candidate_id===effectiveSelected)){
  rows.splice(0,1,olderSelection);
 }
 const selectedIndex=rows.findIndex(p=>p.candidate_id===effectiveSelected);
 const index=effectiveSelected?selectedIndex:rows.length-1;
 const point=rows[index];
 const polar=(v:number,r:number)=>({x:160-Math.cos(v*Math.PI)*r,y:110-Math.sin(v*Math.PI)*r});
 const arc=(a:number,b:number)=>{const start=polar(a,88),end=polar(b,88);return `M${start.x} ${start.y} A88 88 0 0 1 ${end.x} ${end.y}`};
 const macroPoint=point?.macro??null;
 const completed=(p:ConfidencePoint|undefined)=>p?.assessment_status==='COMPLETED'||(!p?.assessment_status&&unit(p?.confidence));
 const macroP2Score=macroPoint?.pass2.status==='REVIEWED'&&unit(macroPoint.pass2.confidence)?macroPoint.pass2.confidence:null;
 const rawScore=available&&completed(point)&&unit(point?.confidence)?point.confidence:null;
 const score=available&&macroP2Score!==null?macroP2Score:rawScore;
 const reference=available?(unit(macroPoint?.pass2.threshold)?macroPoint.pass2.threshold:(unit(point?.threshold)?point.threshold:null)):null;
 const DIAL_COLORS=['#64d697','#b4d566','#ebce67','#ed995d','#e86a7c'];
 const dialColor=(val:number|null)=>{
  if(val===null)return'#b9a9cb';
  const clamped=Math.max(0,Math.min(0.999,val));
  return DIAL_COLORS[Math.floor(clamped*5)]??'#b9a9cb';
 };
 const [dialAnimVal,setDialAnimVal]=useState(0);
 useEffect(()=>{
  if(score===null){setDialAnimVal(0);return}
  if(prefersReducedMotion()){setDialAnimVal(score);return}
  const sweepMs=850,holdMs=1000,fadeMs=700,restMs=300;
  const cycleMs=sweepMs+holdMs+fadeMs+restMs;
  let raf=0,start=performance.now();
  const step=(now:number)=>{
   if(!document.hidden){
    const elapsed=(now-start)%cycleMs;
    if(elapsed<sweepMs){
     const t=elapsed/sweepMs;
     const ease=1-Math.pow(1-t,3);
     setDialAnimVal(score*ease);
    }else if(elapsed<sweepMs+holdMs){
     setDialAnimVal(score);
    }else if(elapsed<sweepMs+holdMs+fadeMs){
     const t=(elapsed-sweepMs-holdMs)/fadeMs;
     const ease=0.5-0.5*Math.cos(Math.PI*t);
     setDialAnimVal(score*(1-ease));
    }else{
     setDialAnimVal(0);
    }
   }
   raf=requestAnimationFrame(step);
  };
  raf=requestAnimationFrame(step);
  return()=>cancelAnimationFrame(raf);
 },[score,point?.candidate_id]);
 const assessmentStatus=point?.assessment_status??(unit(point?.confidence)?'COMPLETED':'NOT_ASSESSED');
 const assessmentFailure=ownerErrorCode(point?.reason)??'AI_ASSESSMENT_UNAVAILABLE';
 const telemetryLabel=loadError?ownerMessage(loadError,"Không đọc được dữ liệu thực thi."):"Đang tải dữ liệu thực thi";
 const evidenceLabel=!available?telemetryLabel:
   (macroP2Score!==null&&rawScore===null)?'MACRO PASS 2 · NOT CANDIDATE ADVISORY':
   score!==null?'CANDIDATE ADVISORY · COMPLETED':
    assessmentStatus==='UNAVAILABLE'?ownerMessage(assessmentFailure,"Không đánh giá được bằng AI."):
   assessmentStatus==='PENDING'&&worker==='NO_HEARTBEAT'?'AI PENDING · WORKER NO HEARTBEAT':
   assessmentStatus==='PENDING'?'AI ASSESSMENT PENDING':
   'NOT ASSESSED · NO AI CONFIDENCE';
 const displayScore=score===null?null:(prefersReducedMotion()?score:dialAnimVal);
 const needle=displayScore===null?null:polar(displayScore,70);
 const shortSymbol=(raw:string)=>{
  const sym=canonicalSymbol(raw);
  return sym.endsWith("USD")&&sym.length>3?sym.slice(0,-3):sym;
 };
 const pointSignal=(p:ConfidencePoint)=>{
  const side=(p.side==='BUY'||p.side==='SELL')?p.side:(p.macro?.pass1.direction==='BUY'||p.macro?.pass1.direction==='SELL'?p.macro.pass1.direction:null);
  return {symbol:shortSymbol(p.symbol),side:side==='BUY'?'B':side==='SELL'?'S':null};
 };
 const pointTime=(iso:string)=>new Date(iso).toLocaleTimeString('vi-VN',{timeZone:'Asia/Ho_Chi_Minh',hour12:false});

 return <section className="lc-panel lc-confidence-history" aria-label="Candidate confidence history">
  <div className="lc-panel-title">08 / CANDIDATE CONFIDENCE</div>
  <div className="lc-confidence-split"><svg viewBox="40 0 240 155" className="lc-confidence-chart lc-confidence-dial" role="img" aria-label={`AI confidence ${score===null?'N/A':score.toFixed(2)}, scale 0 to 1; reference ${reference===null?'N/A':reference.toFixed(2)}`}>
   <path d={arc(0,1)} fill="none" stroke="#382b47" strokeWidth="18"/>
   {DIAL_COLORS.map((color,i)=><path key={color} className="lc-dial-band" d={arc(i/5+.008,(i+1)/5-.008)} fill="none" stroke={color} strokeWidth="12"/>)}
   {[0,.25,.5,.75,1].map(v=>{const p=polar(v,108);return <text key={v} x={p.x} y={p.y+4} textAnchor="middle">{v===1?'1':v===0?'0':v.toFixed(2)}</text>})}
   {reference!==null&&<path className="lc-dial-reference" d={`M${polar(reference,76).x} ${polar(reference,76).y} L${polar(reference,99).x} ${polar(reference,99).y}`}><title>Advisory reference {reference.toFixed(2)}</title></path>}
   {needle&&<g className="lc-dial-needle" data-value={score}><path d={`M155 112 L${needle.x} ${needle.y} L165 112 Z`} fill="#f5eaff"/><circle cx="160" cy="110" r="6" fill="#d7b9f3" stroke="#ffffff"/></g>}
   <text className="lc-dial-value" x="160" y="139" textAnchor="middle" fill={dialColor(displayScore)}>{displayScore===null?'N/A':displayScore.toFixed(2)}</text>
   </svg><div className="lc-candidate-recent" aria-label="Recent candidates">{[...rows].reverse().map(p=>{const signal=pointSignal(p);return <button type="button" key={p.candidate_id} aria-pressed={point?.candidate_id===p.candidate_id} onClick={()=>{if(onSelect)onSelect(p.candidate_id);else setLocalSelected(p.candidate_id);}}><small className="lc-candidate-signal">{signal.side&&<span className={"lc-candidate-side "+(signal.side==="B"?"is-buy":"is-sell")}>{signal.side}</span>}{signal.side&&" · "}{signal.symbol}</small><time dateTime={p.generated_at_utc}>{pointTime(p.generated_at_utc)}</time></button>})}{!rows.length&&<small>{available?'NO HISTORY':telemetryLabel}</small>}</div></div>
  <div className="lc-confidence-footer" style={{display:'flex',flexDirection:'column',alignItems:'flex-start',gap:'2px'}}>
     <span className="lc-confidence-strategy" title={point?strategyTitle(point.strategy_id):undefined}>{point?strategyTitle(point.strategy_id):(available?'—':telemetryLabel)}</span>
     <small role="status" data-ai-assessment-status={assessmentStatus} title={!available?ownerErrorCode(loadError):assessmentStatus==='UNAVAILABLE'?assessmentFailure:undefined} style={{fontSize:'9px',opacity:.78,overflowWrap:'anywhere'}}>{evidenceLabel}</small>
   </div>
 </section>;
}
