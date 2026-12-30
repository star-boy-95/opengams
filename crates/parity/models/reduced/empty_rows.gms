* Python: 1/2, obj 3. Rust: 6/14, no solution.
set i /a,b/, n(i); n(i) = no; variable q(i), obj; equation o, b(i);
o.. obj =e= 3 + sum(n, sqr(q(n) - 1));
b(i).. sum(n, q(n)) =e= 0;
model m /o,b/; option qcp = ipopt; solve m using qcp min obj; display obj.l;
