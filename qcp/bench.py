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
p,c=Profile().measure('q',lambda:opengams.run_gams(src))
print(p)
for s in c.solves: print(s.result.model_status,s.result.objective_value,s.result.message)
