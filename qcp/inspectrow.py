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
def stop(self,p,*args):
 for eq in p.equations:
    if len(eq.linear_coeffs)<1000: continue
    n=eq.exact()
    from collections import Counter
    print(eq.full_name,len(eq.linear_coeffs),Counter((type(t).__name__,getattr(t,'op',None),tuple(type(c).__name__ for c in t.children())) for t in n._post_order()))
    print(Counter((abs(t.left.value)==1,abs(t.right.value)==1) for t in n._post_order() if getattr(t,'op','')=='*' and type(t.left).__name__==type(t.right).__name__=='NLConst'))
 raise SystemExit
GAMSRuntime._run_solver=stop
opengams.run_gams(src)
