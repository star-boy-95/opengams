* The slopes of x are 1e-10 and 1e-7, but five times that once rounded.
* The optima are 1.01 and 1.
positive variables x, y;
variable z;
x.up = 1;
equations f1, g1, f2, g2;
f1.. z =e= x + 0.01*sqr(x);
g1.. 1e6*(sqrt(2)*sqrt(2) - 2 + 1e-16)*x + y =l= 1e-10;
f2.. z =e= x;
g2.. 1e9*(sqrt(2)*sqrt(2) - 2 + 1e-16)*x + y =l= 1e-7;
model m1 /f1, g1/;
model m2 /f2, g2/;
solve m1 using qcp maximizing z;
x.lo = 0.5;
option nlp = ipopt;
solve m2 using nlp maximizing z;
