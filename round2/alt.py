from run import *
from opengams.ir import EqSense
for i in [2,3,16]:
 p=base/Path('collect.log').read_text().splitlines()[i-1];a=compare.parse_gams_lst(p.with_suffix('.lst'))
 print(i,opengams.__file__)
 c=opengams.run_gams(p.read_text(errors='replace'))
 for sol,ref in zip(c.solves,a.solves,strict=True):
  prob=sol.problem;v={(r.symbol.lower(),tuple(x.lower() for x in r.key)):r.level.value for r in ref.variables}
  eps={(r.symbol.lower(),tuple(t.lower() for t in r.key)):r.level.ulp_half for r in ref.variables}
  u=[eps[o.symbol.lower(),tuple(t.lower() for t in o.indices)] for o in prob.variables]
  x=[v[o.symbol.lower(),tuple(t.lower() for t in o.indices)] for o in prob.variables]
  assert all(o.lower-1e-6<=x[o.col]<=o.upper+1e-6 for o in prob.variables)
  assert all(abs(x[o.col]-round(x[o.col]))<1e-6 for o in prob.variables if o.var_type.name in ['INTEGER','BINARY'])
  for vec in (x,sol.result.primal):
   assert abs(vec[prob.objective_col]-ref.objective_value.value)<1e-6
   for e in prob.equations:
    dev=sum(vec[j]*k for j,k in e.linear_coeffs.items())-e.rhs
    assert abs(dev)<1e-6+(sum(u[j]*abs(k) for j,k in e.linear_coeffs.items()) if vec is x else 0) or (e.sense==EqSense.LE and dev<0) or (e.sense==EqSense.GE and dev>0),(e.symbol,dev)
  print(len(x),len(prob.equations),sum(abs(t-u)>1e-6 for t,u in zip(x,sol.result.primal)))
