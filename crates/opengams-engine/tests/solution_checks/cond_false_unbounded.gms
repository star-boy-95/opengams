* The condition is true, so x is at most 1. Rounding drops the row and leaves
* the model unbounded.
positive variable x;
variable z;
equations o, c;
o.. z =e= x;
c$((sqrt(2)*sqrt(2) - 2 - 1e-16) < 0).. x =l= 1;
model m /all/;
solve m using lp maximizing z;
