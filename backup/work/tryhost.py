from pathlib import Path
import os,json,sys
from types import SimpleNamespace
from run import replay,diff,ROOT
w=Path(os.environ["WORK"])
args=SimpleNamespace(work=w,timeout=60,bin=ROOT / ("target/release/ogrun" if '--rel' in sys.argv else "target/debug/ogrun"),trust_fixtures=True)
for source in sys.stdin.read().split("\n---\n"):
 data={"source":source,"options":{"allow_exec":True}}
 out,_=replay(data,"rust",args)
 ref,_=replay(data,"python",args)
 print(diff(ref,out) or 'match')
 if '--out' in sys.argv or diff(ref,out):print('ref',str(ref)[:750],'\nout',str(out)[:750])
