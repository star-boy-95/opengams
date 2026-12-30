* Python: 16 Solved (from another start). Rust: 5 Locally Infeasible.
set i /1*3/; variable q(i),p(i); equation d(i),s(i);
d(i).. log(q(i)) =e= 2.23 + ord(i)/7 - 0.611/ord(i)*p(i);
s(i).. q(i) =e= sqr(p(i)) + 1;
q.lo(i) = 1e-3; model m /all/; solve m using cns; display q.l, p.l, m.modelstat;
