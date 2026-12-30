* Welfare maximum with quantities in single units (concave QP, one resource limit).
* Python: 2 Locally Optimal. Rust stops: "unconfirmed IPOPT status 3".
Set i /1*3/; Alias (i,j); Parameter q0(i) /1 2.30821e+07, 2 6.64245e+07, 3 2.40942e+07/, p0(i) /1 3.44983, 2 7.08271, 3 8.17426/, el(i) /1 0.975536, 2 1.46408, 3 2.10675/, sh(i) /1 0.378722, 2 0.133768, 3 0.500084/; Positive Variables q(i), l(i); Variable z; Equations o, c, h(i);
o.. z =e= sum(i, p0(i)*q(i) - 0.5*p0(i)*sqr(q(i))/q0(i)/el(i)); c.. sum(i, q(i)) =l= 1.71719e+08; h(i).. q(i) =l= 2*q0(i);
q.l(i) = 0; l.l(i) = q0(i); l.up(i) = 1e3*q0(i);
Model m /all/; solve m using nlp max z; Parameter rel(i); rel(i) = q.l(i)/q0(i); display rel, z.l, c.m, m.modelstat;
