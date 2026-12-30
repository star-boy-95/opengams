* x = 0 is a local minimum, 62 above the best value 999999938.03. The gap is
* small only next to the two large terms, and the user allows none.
binary variable b;
variables x, u, y, w, z;
y.lo = 0; y.up = 1; w.lo = 0; w.up = 1;
x.lo = 0; x.up = 2; x.l = 0;
u.lo = 0; u.up = 4; u.l = 0;
equations c, o_minlp, q_miqcp, o_miqcp;
c..       y + w =e= 1;
o_minlp.. z =e= 1e9*y + 1e9*w + b + 200*sqr(x) - 300*power(x,3) + 100*power(x,4);
q_miqcp.. u =e= sqr(x);
o_miqcp.. z =e= 1e9*y + 1e9*w + b + 40*u - 60*u*x + 20*sqr(u);
model m_minlp /c, o_minlp/;
model m_miqcp /c, q_miqcp, o_miqcp/;
m_minlp.optca = 0; m_minlp.optcr = 0;
m_miqcp.optca = 0; m_miqcp.optcr = 0;
solve m_minlp using minlp minimizing z;
solve m_miqcp using miqcp minimizing z;
