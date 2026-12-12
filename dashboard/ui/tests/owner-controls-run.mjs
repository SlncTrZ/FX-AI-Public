// Boot the disposable real-backend fixture, then run owner acceptance twice
// (owner + authenticated viewer). Loopback only; no product configuration changes.
import {spawn} from "node:child_process";
import {copyFileSync,existsSync,mkdtempSync,readFileSync,rmSync} from "node:fs";
import {tmpdir} from "node:os";
import {join,resolve} from "node:path";
const ui=resolve(import.meta.dirname,"..");
const root=resolve(ui,"../..");
const dir=mkdtempSync(join(tmpdir(),"forex-owner-browser-"));
const verifiedRoot=process.env.FOREX_UI_VERIFIED_ROOT;
const expectedRelease=process.env.FOREX_UI_EXPECT_RELEASE_ID;
if(Boolean(verifiedRoot)!==Boolean(expectedRelease))throw Error("FIXTURE_RELEASE_INPUTS_REQUIRED");
if(verifiedRoot)copyFileSync(join(verifiedRoot,"release_bundle.json"),join(dir,"release_bundle.json"));
const sleep=ms=>new Promise(ok=>setTimeout(ok,ms));
const fixture=spawn(process.env.PYTHON||"python",["-B","tests/owner_ui_fixture.py",dir],{
 cwd:root,env:{...process.env,PYTHONPATH:join(root,"src")},stdio:"inherit"});
const portFile=join(dir,"port");
for(let i=0;i<160&&!existsSync(portFile);i++)await sleep(250);
if(!existsSync(portFile)){
 fixture.kill();
 throw Error("OWNER_FIXTURE_NOT_READY");
}
const base="http://127.0.0.1:"+readFileSync(portFile,"utf8").trim();
const run=async env=>{
 for(let attempt=0;attempt<(expectedRelease?1:2);attempt++){
  const code=await new Promise(ok=>{
   const child=spawn(process.execPath,[join(import.meta.dirname,"owner-controls-browser.mjs")],{
    cwd:ui,stdio:"inherit",env:{...process.env,FOREX_UI_FIXTURE_URL:base,...env}});
   child.on("exit",value=>ok(value??1));
  });
  if(code===0)return 0;
 }
 return 1;
};
try{
 const owner=await run({});
 const viewer=owner===0?await run({FOREX_UI_VIEWER_ONLY:"1"}):owner;
 if(owner!==0||viewer!==0)process.exitCode=1;
}finally{
 fixture.kill();
 if(process.platform!=="win32")rmSync(dir,{recursive:true,force:true});
}
