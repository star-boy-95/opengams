import opengams
s="""option iterlim=1;
set i /1*9/; binary variable b(i); variable z;
equations cap, gain;
cap.. sum(i,ord(i)*b(i)) =l= 18;
gain.. z =e= sum(i,mod(7*ord(i),11)*b(i));
model m /all/; solve m using mip maximizing z; display gain.m;"""
for n in [9,12,15,20]:
 t=s.replace('*9',f'*{n}').replace('= 18',f'= {n*n//4}')
 for l in [1,100000]:
  u=t.replace('iterlim=1',f'iterlim={l}');c=opengams.run_gams(u);r=c.solves[0].result
  print(opengams.__file__,n,l,r.model_status,r.iterations,r.objective_value,r.message,c.displays[-1].data)
  if l==1 and r.iterations>0:open('mip.gms','w').write(u)
 if r.iterations>0:break
