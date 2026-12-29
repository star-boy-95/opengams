from run import *
for name,s in {
'cancel':"Set i /a,b/; alias(i,j); variables x(i,j),z; equations sym(i,j),cost; sym(i,j).. x(i,j)=e=x(j,i); cost.. z=e=0; model m /all/; solve m using lp minimizing z; display m.numequ;",
'star':"$setglobal off '*'\n%off%$include missing.gms\nscalar a /1/; display a;",
'disp':"scalars a /1/, b /2/, c /3/; display a b, c;",
'local':"variables x,z; equations cap,cost; cap.. x=l=8; cost.. z=e=x; model m /all/; solve m using dnlp maximizing z;",
'budget':"option iterlim=1; binary variable b; positive variable x; variable z; equations cap,cost; cap.. x=l=2*b; cost..z=e=x; model m /all/; solve m using mip maximizing z; display cap.m;"
}.items():
 print(name,opengams.__file__);Path(name+'.gms').write_text(s)
 try:
  c=opengams.run_gams(s);print([(v.result.model_status,v.result.message,v.problem.num_eqs,v.result.iterations) for v in c.solves],[(d.label,d.data) for d in c.displays])
 except Exception as e:print(str(e))
