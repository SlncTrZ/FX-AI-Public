import assert from "node:assert/strict";
import { test } from "node:test";
import fs from "node:fs";
import path from "node:path";
import { createHash } from "node:crypto";
const root=path.resolve(import.meta.dirname,"..");
const fixed=["index.html","package.json","package-lock.json","tsconfig.json","vite.config.ts","tailwind.config.js","postcss.config.js"];
function allFiles(dir){
 return fs.readdirSync(path.join(root,dir),{withFileTypes:true}).flatMap(e=>{
   const file=path.posix.join(dir,e.name);
   return e.isDirectory()?allFiles(file):e.isFile()?[file]:[];
 });
}
test("a bundle exists and includes a self-hosted JS module",()=>{
 const html=fs.readFileSync(path.join(root,"dist/index.html"),"utf8");
 assert.match(html,/<div id="root">/);
 assert.match(html,/assets\/index-[A-Za-z\d_-]+\.js/);
});
test("build fingerprint exactly binds package lock and React source",()=>{
 const manifest=JSON.parse(fs.readFileSync(path.join(root,"dist/build-integrity.json"),"utf8"));
 const hash=createHash("sha256");
 const names=[...fixed,...allFiles("src")].sort();
 for(const name of names){
  hash.update(name);
  hash.update(Buffer.from([0]));
  hash.update(fs.readFileSync(path.join(root,name)));
  hash.update(Buffer.from([0]));
 }
 assert.equal(manifest.schema_version,2);
 assert.equal(typeof manifest.release_id,"string");
 if(manifest.release_id){
  const html=fs.readFileSync(path.join(root,"dist/index.html"),"utf8");
  const entry=html.match(/src="(\/assets\/[A-Za-z0-9._-]+\.js)"/);
  assert.ok(entry);
  assert.ok(fs.readFileSync(path.join(root,"dist",entry[1]),"utf8").includes(manifest.release_id));
 }
 assert.equal(manifest.file_count,names.length);
 assert.equal(manifest.source_sha256,hash.digest("hex"));
});

test("market presentation preserves the owner authorization protocol",()=>{
 const source=fs.readFileSync(path.join(root,"src/LiveCockpit.tsx"),"utf8");
 for(const text of ["X-Forex-AI-Action","CONTROL_NOT_ACKNOWLEDGED","capabilityScope","disabled={ !ownerControls }".replaceAll(" ",""),"confirmation:expect","confirmation: \"RESET SESSION\""])
  assert.ok(source.includes(text),text);
 assert.doesNotMatch(source,/EXACT CONFIRMATION|Nhập chính xác/);
 assert.match(source,/SYSTEM DEGRADED/);
  assert.match(source,/status\?\.health\.reasons\.map\(reason\s*=>\s*<OwnerErrorNotice\b[^>]*error=\{reason\}/);
});
test("matrix visual logic consumes broker tick history without fake random data",()=>{
 const source=fs.readFileSync(path.join(root,"src/live-matrix.ts"),"utf8");
 assert.doesNotMatch(source,/Math.random|fetch\(/);
 assert.match(source,/#ce7aff/);
 assert.match(source,/history.slice\(0,-1\)/);
});
