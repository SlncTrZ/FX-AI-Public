// Boot the disposable real-backend fixture, then run owner acceptance twice
// (owner + authenticated viewer). Loopback only; no product configuration changes.
import {once} from "node:events";
import {spawn} from "node:child_process";
import {copyFileSync,existsSync,mkdtempSync,readFileSync,rmSync} from "node:fs";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
const ui=resolve(import.meta.dirname,"..");
const root=resolve(ui,"../..");
const verifiedRoot=process.env.FOREX_UI_VERIFIED_ROOT;
const expectedRelease=process.env.FOREX_UI_EXPECT_RELEASE_ID;
if(Boolean(verifiedRoot)!==Boolean(expectedRelease))throw Error("FIXTURE_RELEASE_INPUTS_REQUIRED");
const sleep=ms=>new Promise(ok=>setTimeout(ok,ms));

// Both roles exercise mutable YAML, audit rows and ACKs. Never let a failed
// toggle, or even a successful prior run, seed the next browser's state.
const attemptBrowser=async env=>{
 const dir=mkdtempSync(join(tmpdir(),"forex-owner-browser-"));
 let fixture;
 try{
  if(verifiedRoot)copyFileSync(join(verifiedRoot,"release_bundle.json"),join(dir,"release_bundle.json"));
  fixture=spawn(process.env.PYTHON||"python",["-B","tests/owner_ui_fixture.py",dir],{
   cwd:root,windowsHide:true,env:{...process.env,PYTHONPATH:join(root,"src"),FOREX_FIXTURE_STOP_ON_EOF:"1"},stdio:["pipe","inherit","inherit"]});
  await once(fixture,"spawn");
  const portFile=join(dir,"port");
  for(let i=0;i<160&&!existsSync(portFile)&&fixture.exitCode===null;i++)await sleep(250);
  if(!existsSync(portFile))throw Error("OWNER_FIXTURE_NOT_READY");
  const base="http://127.0.0.1:"+readFileSync(portFile,"utf8").trim();
  return await new Promise((ok,fail)=>{
   const child=spawn(process.execPath,[join(import.meta.dirname,"owner-controls-browser.mjs")],{
    cwd:ui,windowsHide:true,stdio:"inherit",env:{...process.env,FOREX_UI_FIXTURE_URL:base,...env}});
   child.once("error",fail);
   child.once("exit",value=>ok(value??1));
  });
 }finally{
  if(fixture?.pid&&fixture.exitCode===null&&fixture.signalCode===null){
   await new Promise(done=>{
    const timeout=setTimeout(()=>fixture.kill(),5000);
    fixture.once("exit",()=>{clearTimeout(timeout);done()});
    fixture.stdin.end();
   });
  }
  // Windows may retain SQLite WAL handles briefly after process exit.
  rmSync(dir,{recursive:true,force:true,maxRetries:process.platform==='win32'?10:3,retryDelay:150});
 }
};
const run=async env=>{
 for(let attempt=0;attempt<(expectedRelease?1:2);attempt++){
  if(await attemptBrowser(env)===0)return 0;
 }
 return 1;
};
const owner=await run({FOREX_UI_VIEWER_ONLY:""});
const viewer=owner===0?await run({FOREX_UI_VIEWER_ONLY:"1"}):owner;
if(owner!==0||viewer!==0)process.exitCode=1;
