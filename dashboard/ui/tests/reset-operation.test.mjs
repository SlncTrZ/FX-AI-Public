import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import ts from "typescript";
const source=fs.readFileSync(new URL("../src/reset-operation.ts",import.meta.url),"utf8");
const compiled=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ES2022,target:ts.ScriptTarget.ES2022}}).outputText;
const {beginResetOperation,completeResetOperation}=await import("data:text/javascript;base64,"+Buffer.from(compiled).toString("base64"));
const storage=()=>{const m=new Map();return {getItem:k=>m.get(k)??null,setItem:(k,v)=>m.set(k,v),removeItem:k=>m.delete(k)}};
const a={login:123,server:"broker-a",currency:"USD"};
test("lost response and remount/reload reuse unresolved request, acknowledgment permits explicit new operation",()=>{
 const store=storage();let n=0;const uuid=()=>`request-${++n}`;
 const first=beginResetOperation(store,a,uuid);
 assert.equal(beginResetOperation(store,{...a},uuid),first);
 completeResetOperation(store,a,first,a);
 assert.notEqual(beginResetOperation(store,a,uuid),first);
});
test("account server and currency isolate unresolved operations",()=>{
 const store=storage();let n=0;const uuid=()=>String(++n);
 const first=beginResetOperation(store,a,uuid);
 for(const other of [{...a,login:124},{...a,server:"broker-b"},{...a,currency:"EUR"}])assert.notEqual(beginResetOperation(store,other,uuid),first);
 assert.equal(beginResetOperation(store,a,uuid),first);
});
test("missing identity, corrupt persistence or storage failure fail closed before sending",()=>{
 assert.throws(()=>beginResetOperation(storage(),{...a,currency:""},()=>"id"));
 assert.throws(()=>beginResetOperation({getItem:()=>"broken"},a,()=>"id"));
 assert.throws(()=>beginResetOperation({getItem:()=>null,setItem:()=>{throw Error("disabled")}},a,()=>"id"));
});
test("stale acknowledgment cannot clear another unresolved operation",()=>{
 const store=storage();const id=beginResetOperation(store,a,()=>"current");
 completeResetOperation(store,a,"old",a);
 assert.equal(beginResetOperation(store,a,()=>"new"),id);
});
test("wrong-account acknowledgment cannot resolve confirmed account operation",()=>{
 const store=storage();const id=beginResetOperation(store,a,()=>"current");
 for(const other of [{...a,login:456},{...a,server:"other"},{...a,currency:"EUR"},null]){
  assert.throws(()=>completeResetOperation(store,a,id,other),/RESET_ACK_ACCOUNT_MISMATCH/);
  assert.equal(beginResetOperation(store,a,()=>"new"),id);
 }
});
