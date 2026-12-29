import os,sys,resource,time,json,hashlib,pickle
resource.setrlimit(resource.RLIMIT_AS,(3600<<20,3600<<20))
import opengams
print(opengams.__file__,os.getloadavg(),flush=True)
from scripts.profile_run import Profile
from opengams.lang.runtime import GAMSRuntime
from opengams.solvers.ipopt import _Session
p=Profile()
orig=GAMSRuntime._run_solver
run=_Session._run
def timed(self,*args,**kwargs):
 t=time.perf_counter()
 r=run(self,*args,**kwargs)
 print('attempt',round(time.perf_counter()-t,3),r.status,flush=True)
 return r
_Session._run=timed
def solve(self,*args,**kwargs):
 r=orig(self,*args,**kwargs)
 key=hashlib.sha256(pickle.dumps((r.primal,r.reduced_costs,r.equation_levels,r.duals))).hexdigest()
 print('solve',next(counter),r.solve_status.value,r.model_status.value,r.objective_value,r.iterations,key,r.message,flush=True)
 print('cum',round(time.perf_counter()-start,3),resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,os.getloadavg(),flush=True)
 return r
GAMSRuntime._run_solver=solve
counter=iter(range(1,1000))
src=open(sys.argv[1]).read()
start=time.perf_counter()
report,c=p.measure('svm',lambda:GAMSRuntime(record_solve=lambda record:None).run_source(src))
print(json.dumps(report),flush=True)
