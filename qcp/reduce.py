import os,resource,signal,sys,time
resource.setrlimit(resource.RLIMIT_AS,(3300<<20,3300<<20))
signal.alarm(100)
import opengams
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers import clarabel as cl
from opengams.ir import verify_primal_feasibility,misjudged_rows
print(opengams.__file__,os.getloadavg(),flush=True)
src=open('dual.gms').read()
def capture(self,p,*args):
 global prob
 for eq in p.equations:eq.exact()
 prob=p
 raise StopIteration
GAMSRuntime._run_solver=capture
def model(text):
 try:GAMSRuntime().run_source(text)
 except StopIteration:return prob
full=model(src)
start=time.perf_counter()
p=model(src.replace('/ all /','/ cons, defdual_obj, cons_v, cons1_alpha, cons2_alpha /'))
print('columns',p.num_vars,full.num_vars,'build',time.perf_counter()-start,flush=True)
assert p.num_vars+1==full.num_vars
def report(r):
 print('result',r.model_status,r.objective_value,r.message,time.perf_counter()-start,flush=True)
 values={v.full_name:r.primal[v.col] for v in p.variables}
 x=[values.get(v.full_name,0.) for v in full.variables]
 row=next(e for e in full.equations if e.symbol=='defobj')
 col=next(v.col for v in full.variables if v.symbol=='obj')
 val,g=row.eval_residual(x)
 x[col]=-val/g[col]
 print('restored',x[col],verify_primal_feasibility(full,x,feas_tol=1e-6),misjudged_rows(full,x,local=True),time.perf_counter()-start,flush=True)
class Trial(cl.ClarabelSolver):
 def _solve_raw(self,p):
    r=super()._solve_raw(p)
    report(r)
    return r
r=Trial().solve(p)
print('gated',r.model_status,r.objective_value,r.message,time.perf_counter()-start,os.getloadavg(),flush=True)
