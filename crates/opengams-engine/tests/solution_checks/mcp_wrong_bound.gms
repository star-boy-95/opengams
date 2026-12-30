* The first equation fixes y = 0. The second is then negative on the whole
* range of x, so x is at its upper bound 1.
variables y;
positive variable x;
x.up = 1;
x.l = 0;
y.l = 0;
equations e1, e2;
e1.. y =e= 0;
e2.. 1e6*y + 1e-8*x - 5e-7 =e= 0;
model m /e1.y, e2.x/;
solve m using mcp;
