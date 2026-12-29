import opengams
from opengams.lang.precise import precise_interval
from opengams.lang.ad import NLBinOp,NLConst,NLVar
from opengams.ir import verify_primal_feasibility
print(opengams.__file__)
src='''variables x,z; equations f,guard;
f.. z=e=sqr(x);
guard.. ((1e16+1)-1e16)+x-1=l=10;
model m /all/; solve m using dnlp minimizing z;'''
c=opengams.run_gams(src)
s=c.solves[0]; p=s.problem; r=s.result
print(r.model_status,r.primal,r.objective_value)
e=p.equations[1]
print(e.linear_coeffs,e.rhs)
c=opengams.run_gams(src.replace("/all/","/f/"))
r=c.solves[0].result
print("frozen",r.model_status,r.primal)
x=r.primal[1]
box=[(0.,0.),(x-1e-6,x+1e-6)]
print('folded',precise_interval(NLBinOp('-',NLVar(1),NLConst(e.rhs-10)),box))
print('written',precise_interval(NLBinOp('+',e.exact(),NLConst(10)),box))
print('objective residual at zero on both sides',0**2,-0)
assert x==0 and r.is_optimal
low,high=precise_interval(NLBinOp('-',NLVar(1),NLConst(e.rhs-10)),box)
assert high<0
lo,hi=precise_interval(NLBinOp('+',e.exact(),NLConst(10)),box)
assert lo<0<hi
from decimal import Decimal
def original(x):
 v=Decimal(x)
 return v*v if (Decimal('1e16')+1-Decimal('1e16'))+v-1<=0 else -v
assert original(x)==0 and all(original(10.**-n)<0 for n in range(1,26))
print('folded box would give false status 2 with feasible original point. exact box rejects it')
