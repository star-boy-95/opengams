import sys,os,resource
resource.setrlimit(resource.RLIMIT_AS,(3700<<20,3700<<20))
import opengams
print(opengams.__file__,os.getloadavg(),flush=True)
from scripts.profile_run import Profile
src="""set i /1*6000/;
variables x(i),z; equations c(i),obj;
c(i).. x(i)=g=ord(i)/card(i);
obj.. z=e=sum(i,sqr(x(i)));
model m /all/; solve m using qcp minimizing z;"""
if len(sys.argv)>1: src=open(sys.argv[1]).read()
from opengams.lang.runtime import GAMSRuntime
from opengams.ir import misjudged_rows
def stop(self,problem,*args):
    assert not misjudged_rows(problem,[1.0]*problem.num_vars,local=True)
    raise SystemExit
GAMSRuntime._run_solver=stop
opengams.run_gams(src)
