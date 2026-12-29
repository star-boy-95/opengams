import os,sys,resource,time
resource.setrlimit(resource.RLIMIT_AS,(3000<<20,3000<<20))
import opengams, opengams.ir as ir
from opengams.lang.runtime import GAMSRuntime
print(opengams.__file__,os.getloadavg(),flush=True)
old=open('base/opengams/ir.py').read()
scope=vars(ir).copy()
exec('from __future__ import annotations\n'+old[old.index('def _literal_row'):old.index('def _float_slack')],scope)
ix=0
def check(self,problem,*args):
 global ix
 ix+=1
 x=[v.initial for v in problem.variables]
 rows=[r for r in problem.equations if r.is_linear]
 for r in rows:r.exact()
 timings=[]
 for fn in (scope['_linear_row_differs'],ir._linear_row_differs):
    t=time.perf_counter()
    assert not any(fn(r,problem.variables,{},x) for r in rows)
    timings.append(time.perf_counter()-t)
 print(ix,len(rows),timings,os.getloadavg(),flush=True)
 from opengams.ir import SolveResult,ModelStatus,SolveStatus
 return SolveResult('replay',SolveStatus.NORMAL_COMPLETION,ModelStatus.INTERMEDIATE_NONOPTIMAL,primal=x,objective_value=x[0],duals=[0.]*len(problem.equations),reduced_costs=[0.]*len(x),equation_levels=[0.]*len(problem.equations))
GAMSRuntime._run_solver=check
GAMSRuntime(record_solve=lambda record:None).run_source(open('hw9-1.gms').read())
assert ix==33
