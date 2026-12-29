option iterlim=1;
set i /1*9/; binary variable b(i); variable z;
equations cap, gain;
cap.. sum(i,ord(i)*b(i)) =l= 20;
gain.. z =e= sum(i,mod(7*ord(i),11)*b(i));
model m /all/; solve m using mip maximizing z; display gain.m;