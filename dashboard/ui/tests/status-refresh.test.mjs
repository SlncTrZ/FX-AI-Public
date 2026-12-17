import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import ts from 'typescript';

const code=ts.transpileModule(fs.readFileSync(new URL('../src/http.ts',import.meta.url),'utf8'),{
 compilerOptions:{module:ts.ModuleKind.ES2022,target:ts.ScriptTarget.ES2022}
}).outputText;
const {refreshQueue}=await import('data:text/javascript;base64,'+Buffer.from(code).toString('base64'));

test('manual refresh cancels the slow batch and starts exactly one successor',async()=>{
 const signals=[];
 const queue=refreshQueue(async (_,signal)=>{
  signals.push(signal);
  if(signal)await new Promise(resolve=>signal.addEventListener('abort',resolve,{once:true}));
 });
 queue.request();queue.request(true);queue.request(true);
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(signals.length,2);
 assert.equal(signals[0].aborted,true);
 assert.equal(signals[1].aborted,false);
 queue.dispose();assert.equal(signals[1].aborted,true);
});

test('slow polls never overlap, manual refresh coalesces and supersedes stale results',async()=>{
 const jobs=[],written=[];
 const queue=refreshQueue(async valid=>{
  const id=jobs.length;
  await new Promise(resolve=>jobs.push(resolve));
  if(valid())written.push(id);
 });
 const tick=()=>new Promise(resolve=>setImmediate(resolve));
 queue.request();queue.request();queue.request(true);queue.request(true);
 assert.equal(jobs.length,1);
 jobs[0]();await tick();assert.deepEqual(written,[]);assert.equal(jobs.length,2);
 queue.request();jobs[1]();await tick();assert.deepEqual(written,[1]);assert.equal(jobs.length,2);
 queue.request();queue.request(true);queue.dispose();jobs[2]();await tick();
 assert.deepEqual(written,[1]);assert.equal(jobs.length,3);
});
