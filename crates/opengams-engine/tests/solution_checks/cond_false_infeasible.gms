* The condition is false, so no row limits x or b from below. Rounding adds
* three rows that make the models infeasible.
positive variable x;
binary variable b;
variable z;
x.up = 1;
equations o_lp, c_lp, o_mip, c_mip, o_nlp, c_nlp;
o_lp..  z =e= x;
c_lp$((sqrt(2)*sqrt(2) - 2 - 1e-16) > 0)..  x =g= 2;
o_mip.. z =e= b;
c_mip$((sqrt(2)*sqrt(2) - 2 - 1e-16) > 0).. b =g= 2;
o_nlp.. z =e= sqr(x);
c_nlp$((sqrt(2)*sqrt(2) - 2 - 1e-16) > 0).. x =g= 2;
model m_lp  /o_lp, c_lp/;
model m_mip /o_mip, c_mip/;
model m_nlp /o_nlp, c_nlp/;
solve m_lp  using lp  maximizing z;
solve m_mip using mip maximizing z;
solve m_nlp using nlp minimizing z;
