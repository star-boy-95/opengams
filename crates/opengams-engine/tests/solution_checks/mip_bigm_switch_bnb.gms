* y needs the switch x. Within the integer tolerance x = 0 seems to do.
binary variable x;
positive variable y;
variable z;
y.up = 10;
equations o, e0, e1;
o..  z =e= 1000*x + y;
e0.. y =g= 5e-8;
e1.. y =l= 1e8*x;
model m /all/;
option mip = bnb;
solve m using mip minimizing z;
