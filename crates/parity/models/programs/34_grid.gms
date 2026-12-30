$title Scenario runs on the grid facility
Set s /s1*s4/; Parameter h(s), a(s) /s1 1, s2 2, s3 3, s4 4/, rs(s,*); Scalar cur; Variable x, z; Equation o, c; o.. z =e= sqr(x - cur) + 1; c.. x =l= 3; x.lo = 0; x.up = 10;
Model g /all/; g.solvelink = %solveLink.asyncThreads%; x.l = 1;
loop(s, cur = a(s); solve g using nlp min z; h(s) = g.handle);
Scalar left; left = card(h);
repeat
  loop(s$handleCollect(h(s)), rs(s,'x') = round(x.l,5); rs(s,'z') = round(z.l,5); rs(s,'m') = round(c.m,4); rs(s,'stat') = g.modelstat; display$handleDelete(h(s)) 'delete failed'; h(s) = 0);
until card(h) = 0;
display rs, left;
