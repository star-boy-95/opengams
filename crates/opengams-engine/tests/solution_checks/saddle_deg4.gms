* The origin is a saddle of order four with a zero Hessian.
set i /i1*i17/;
variables x(i), z;
equation f;
f.. z =e= sum(i, power(x(i), 4)) - 3*sqr(x('i1'))*sqr(x('i2'));
x.lo(i) = -1;
x.up(i) = 1;
model m /all/;
option nlp = auglag;
solve m using nlp minimizing z;
