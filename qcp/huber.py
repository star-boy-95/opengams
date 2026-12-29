from pathlib import Path
import os,opengams
print(opengams.__file__,flush=True)
root=Path(os.environ['W'])/'refgams/sources/aopt__OptimizationModels/HuberRegression'
def solve(src):
 c=opengams.run_gams(src,base_dir=str(root))
 r=c.solves[-1].result
 print(r.model_status,r.objective_value,c.vars['beta'].level,r.iterations,flush=True)
 return c,r
qp,qr=solve((root/'HuberQP.gms').read_text())
src=(root/'HuberNLP.gms').read_text()
try:solve(src)
except Exception as e:print(str(e),flush=True)
prior=''
seen=set()
for n in range(16):
 frozen=src.replace('abs(e(i))<=k','take(i)').replace('obj..',"parameter take(i); take(i)=1;\n"+prior+"\nobj..")
 c,r=solve(frozen)
 es=c.vars['e'].level
 mask=tuple(k for k,v in es.items() if abs(v)>1.5)
 print(n,len(mask),min(abs(abs(v)-1.5) for v in es.values()),sum(v*v if abs(v)<=1.5 else 3*abs(v)-2.25 for v in es.values()),flush=True)
 if n and mask==prev:
    print('stable',r.message,flush=True)
    break
 if mask in seen:print('cycle');break
 seen.add(mask);prev=mask
 prior='\n'.join("take('%s')=0;"%k for k in mask)
 for var in ['e','beta']:
    prior+='\n'+'\n'.join("%s.l('%s')=%.17g;"%(var,k[0],v) for k,v in c.vars[var].level.items())
