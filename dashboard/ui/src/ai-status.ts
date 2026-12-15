export function aiStatus(status:string,worker?:string|null):string {
 switch(status){
  case 'RESEARCH_ONLY': return 'Research only';
  case 'INGESTED':
  case 'PENDING': return worker==='NO_HEARTBEAT'?'Worker offline':'AI pending';
  case 'D3_UNAVAILABLE':
  case 'UNAVAILABLE': return 'AI unavailable';
  case 'DISABLED': return 'AI disabled';
  case 'NO_HISTORY': return 'No history';
  default: return 'Not assessed';
 }
}
