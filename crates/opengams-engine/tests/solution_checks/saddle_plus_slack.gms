* The origin is a saddle: z falls along x1 = x2. The row is slack.
set i /i1*i17/;
variables x(i), z;
equations f, g;
f.. z =e= sum(i, sqr(x(i))) - 3*x('i1')*x('i2');
g.. x('i1') =l= 10;
x.lo(i) = -1;
x.up(i) = 1;
model m /all/;
option nlp = auglag;
solve m using nlp minimizing z;
