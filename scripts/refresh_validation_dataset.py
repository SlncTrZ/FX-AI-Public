"""Refresh frozen validation data on .152 via the existing read-only MT5 client.
Run on the gateway with runtime dependencies. Never modifies original parquet files.
"""
from pathlib import Path
import subprocess, shlex, json, sys, os, io
from contextlib import redirect_stdout
from datetime import datetime,timezone
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
os.environ.setdefault("FOREX_AI_CONFIG_DIR", str(Path.home() / ".config" / "forex-ai"))
from forex_ai.config import load_runtime_config
from forex_ai.mt5.client import MT5Client
HOST = os.getenv("FOREX_AI_NODE_SSH_HOST", "operator@compute-node")
def remote(code, data=None):
 r=subprocess.run(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=8",HOST,"python3 -c "+shlex.quote(code)],input=json.dumps(data) if data is not None else None,capture_output=True,text=True,timeout=120)
 if r.returncode:raise RuntimeError("NODE_152_OPERATION_FAILED:"+r.stderr[-500:])
 return json.loads(r.stdout)
def main():
 meta=remote("from pathlib import Path;import pandas as pd,json;p=Path.home()/'fx-data/parquet';print(json.dumps({f.name:int(pd.read_parquet(f,columns=['time'])['time'].max()) for f in sorted(p.glob('*.parquet'))}))")
 cutoff=datetime.now(timezone.utc)
 payload={"cutoff":cutoff.isoformat(),"files":{}}
 c=MT5Client(load_runtime_config())
 try:
  with redirect_stdout(io.StringIO()):
   if not c.connect():raise RuntimeError("BROKER_UNAVAILABLE")
   constants=c.constants()
  for name,last in meta.items():
   symbol,tf=Path(name).stem.rsplit("_",1)
   if tf not in constants:raise RuntimeError("UNKNOWN_TIMEFRAME:"+tf)
   with redirect_stdout(io.StringIO()):
    rows=c.bars_range(symbol,constants[tf],last-86400,cutoff.timestamp())
   if rows is None:raise RuntimeError("BROKER_BARS_UNAVAILABLE:"+name)
   payload["files"][name]=rows
 finally:
  with redirect_stdout(io.StringIO()):c.close()
 code="""from pathlib import Path
import json,sys,hashlib
import pandas as pd
from datetime import datetime
o=json.load(sys.stdin);cutoff=pd.Timestamp(o['cutoff']);source=Path.home()/'fx-data/parquet'
target=Path.home()/'fx-data/snapshots'/('validation-'+cutoff.strftime('%Y%m%dT%H%M%SZ'))
target.mkdir(parents=True,exist_ok=False)
manifest={'cutoff_utc':o['cutoff'],'source':'MT5 broker via existing read-only gateway client','files':[],'errors':[]}
seconds={'M1':60,'M5':300,'M15':900,'M30':1800,'H1':3600,'H4':14400,'D1':86400,'W1':604800}
for name,rows in o['files'].items():
 f=source/name;old=pd.read_parquet(f);tf=f.stem.rsplit('_',1)[1]
 if tf not in seconds:
  manifest['errors'].append({'file':name,'error':'UNSUPPORTED_CLOSE_TIME_RULE'});continue
 new=pd.DataFrame(rows)
 merged=pd.concat([old,new],ignore_index=True) if len(new) else old.copy()
 merged=merged.drop_duplicates('time',keep='last').sort_values('time').reset_index(drop=True)
 merged=merged[merged['time']+seconds[tf]<=cutoff.timestamp()].copy()
 merged['dt']=pd.to_datetime(merged['time'],unit='s',utc=True)
 valid=(merged['time'].notna() & (merged['time']%1==0) & (merged['high']>=merged[['open','close','low']].max(axis=1)) & (merged['low']<=merged[['open','close','high']].min(axis=1)) & (merged[['open','high','low','close']]>0).all(axis=1))
 if merged.empty or not valid.all():
  manifest['errors'].append({'file':name,'error':'INVALID_OHLC_OR_EMPTY','invalid_rows':int((~valid).sum())});continue
 dest=target/name;merged.to_parquet(dest,index=False)
 manifest['files'].append({'file':name,'old_rows':len(old),'rows':len(merged),'fetched_rows':len(rows),'first_open_utc':merged['dt'].iloc[0].isoformat(),'last_open_utc':merged['dt'].iloc[-1].isoformat(),'last_close_utc':pd.to_datetime(int(merged['time'].iloc[-1])+seconds[tf],unit='s',utc=True).isoformat(),'source_sha256':hashlib.sha256(f.read_bytes()).hexdigest(),'snapshot_sha256':hashlib.sha256(dest.read_bytes()).hexdigest()})
manifest['snapshot_path']=str(target)
(target/'manifest.json').write_text(json.dumps(manifest,indent=2))
print(json.dumps(manifest))
"""
 result=remote(code,payload)
 output=Path(__file__).resolve().parents[1]/"research"/"validation-20261102"
 output.mkdir(exist_ok=True)
 (output/"dataset-manifest.json").write_text(json.dumps(result,indent=2))
 print(json.dumps({"snapshot_path":result["snapshot_path"],"files":len(result["files"]),"errors":result["errors"],"cutoff_utc":result["cutoff_utc"]}))
 if result["errors"]:raise SystemExit(2)
if __name__=="__main__":main()
