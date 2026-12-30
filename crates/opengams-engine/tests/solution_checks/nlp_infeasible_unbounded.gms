* No point satisfies the row, although it is violated by only 5e-7 at x = 0.
variables x, y, z;
equations o, c;
o.. z =e= y;
c.. sqr(x) + 5e-7 =l= 0;
model m /all/;
solve m using nlp minimizing z;
