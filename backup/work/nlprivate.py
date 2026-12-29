from pathlib import Path
import os,json,sys,re,time,resource,gzip
from types import SimpleNamespace
from run import cases,replay,ROOT,private_reference,diff,classify,before_solve
w=Path(os.environ["WORK"])
args=SimpleNamespace(work=w,trust_model=True,timeout=420,bin=Path(os.getenv("OGCHECK",ROOT / "target/release/ogrun")))
public=' '.join(s.read_text() for s in Path('crates/opengams-engine/src').rglob('*.rs'))
for name,job,folder in cases("manage",args):
 if name not in sys.argv:continue
 t=time.monotonic()
 store=folder.parent/'observed.gz'
 if '--cached' in sys.argv:
  with gzip.open(store,'rt') as f:out=json.load(f)
  elapsed=0
 else:out,elapsed=replay(job,"rust",args,folder)
 e=out.get("error",out.get("unsupported",{}))
 s=e.get("message","")
 if s and not (s in public or re.fullmatch('unconfirmed IPOPT status -?[0-9]+',s)): s='other'
 print(name,e.get("kind"),e.get("line"),len(e.get("chain",[])), 'before' in out,len(out.get('solves',[])),round(elapsed,3),round(time.monotonic()-t,3),'rss',resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,s)
 if '--write' in sys.argv:
  with gzip.open(store,'wt',compresslevel=1) as f:json.dump(out,f)
 if 'before' not in out:continue
 ref,rt=private_reference(folder,out)
 d=before_solve(ref,out)
 print('before',d=="",round(time.monotonic()-t,3))
 for k,v in ref['before'].items():
   o=out['before'].get(k)
   if type(o)!=type(v): print('type',k);continue
   if k in ['params','vars','eqs','sets','models']:
    if set(o)!=set(v):print(k,'missing',len(v.keys()-o.keys()),'extra',len(o.keys()-v.keys()))
    errs=[]
    for i,(sym,s1) in enumerate(v.items()):
     if sym not in o:continue
     s2=o[sym]
     if s1==s2:continue
     d=diff(s1,s2,False)
     if not d: continue
     errs.append((i,[fld for fld in s1 if s1[fld]!=s2.get(fld)]))
     if len(errs)<8 and k=='params':
      a=s1['records'];b=s2['records']
      x=s1['description'];y=s2['description']
      print('param',i,'arity',len(s1['domain']),'records',len(a),len(b),'zero',len(a)==1 and a[0][1] in (0.,'EPS'),'desc',len(x),len(y),'trim',x.strip()==y.strip(),'prefix',x.startswith(y) or y.startswith(x),'words',len(x.split()),len(y.split()))
    if errs:print(k,len(errs),errs[:5])
   elif o!=v:print(k,'diff')
 print('solves',len(ref['solves']),len(out.get('solves',[])))
 for i,(a,b) in enumerate(zip(ref['solves'],out.get('solves',[]))):
  if i<=2:print('solve',i,a['type'],b['type'],a['solver'],b['solver'],a['model_status'],b['model_status'],len(a['columns']),len(b['columns']),len(a['rows']),len(b['rows']),[k for k in a if diff(a[k],b.get(k),True)])
 print('total',round(time.monotonic()-t,3))
 del out,ref
