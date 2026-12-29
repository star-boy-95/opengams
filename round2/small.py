import opengams
for i in [1,2,3,4,5,10,20,100]:
 s=f"""option iterlim={i};
set i /1*8/;
binary variable b(i); variable z;
equations cap, gain;
cap.. sum(i,ord(i)*b(i)) =l= 16.5;
gain.. z =e= sum(i,(ord(i)+1)*b(i));
model m /all/; solve m using mip maximizing z; display cap.m;"""
 c=opengams.run_gams(s);r=c.solves[0].result
 print(opengams.__file__,i,r.solver_name,r.model_status,r.iterations,r.objective_value,r.message,c.displays[-1].data)
