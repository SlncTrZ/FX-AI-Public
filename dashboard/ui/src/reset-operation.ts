type Account={login:number;server:string;currency:string};
type Store=Pick<Storage,"getItem"|"setItem"|"removeItem">;
function operationKey(account:Account){
 if(!Number.isSafeInteger(account.login)||account.login<=0||!account.server||!account.currency)throw Error("RESET_ACCOUNT_IDENTITY_UNAVAILABLE");
 return "forex-ai-reset-pending:"+JSON.stringify([account.login,account.server,account.currency]);
}
export function beginResetOperation(store:Store,account:Account,uuid:()=>string):string{
 const key=operationKey(account),raw=store.getItem(key);
 if(raw!==null){
  const saved=JSON.parse(raw);
  if(typeof saved.request_id!=="string"||!saved.request_id)throw Error("RESET_OPERATION_STORAGE_INVALID");
  return saved.request_id;
 }
 const request_id=uuid();
 store.setItem(key,JSON.stringify({request_id}));
 return request_id;
}
export function completeResetOperation(store:Store,account:Account,requestId:string,acknowledged:Account|null){
 if(!acknowledged||account.login!==acknowledged.login||account.server!==acknowledged.server||account.currency!==acknowledged.currency)throw Error("RESET_ACK_ACCOUNT_MISMATCH");
 const key=operationKey(account),raw=store.getItem(key);
 if(raw!==null&&JSON.parse(raw).request_id===requestId)store.removeItem(key);
}
