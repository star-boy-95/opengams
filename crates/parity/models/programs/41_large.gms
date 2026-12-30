$title Larger sizes: 60 x 150 transport and a 40-sector price and quantity system
$if not set n $set n 60
$if not set m $set m 150
Set i /i1*i%n%/, j /j1*j%m%/, s /s1*s40/; Alias (s,r);
Parameter cap(i), dem(j), c(i,j); dem(j) = 10 + mod(ord(j)*7, 23); cap(i) = 1.3*sum(j, dem(j))/card(i) + mod(ord(i)*11, 17); c(i,j) = round(5 + 20*abs(sin(ord(i)*1.3) - cos(ord(j)*0.7)), 2);
Positive Variable x(i,j); Variable z; Equation o, su(i), de(j);
o.. z =e= sum((i,j)$(c(i,j) < 25), c(i,j)*x(i,j)); su(i).. sum(j$(c(i,j) < 25), x(i,j)) =l= cap(i); de(j).. sum(i$(c(i,j) < 25), x(i,j)) =g= dem(j);
Model tr /o,su,de/; solve tr using lp min z; Scalar gap; gap = z.l - sum(i, su.m(i)*cap(i)) - sum(j, de.m(j)*dem(j)); abort$(abs(gap) > 1e-5*z.l) 'strong duality', gap;
Parameter a(s,r), f(s), v(s); a(s,r)$(mod(ord(s)*ord(r),5) = 1) = 0.02 + 0.001*mod(ord(s)+3*ord(r),7); f(s) = 100 + 13*mod(ord(s),9); v(s) = 1 - sum(r, a(r,s));
Positive Variables q(s), p(s), d(s); Equations eq(s), ep(s), ed(s); eq(s).. q(s) =e= sum(r, a(s,r)*q(r)) + d(s); ep(s).. p(s) =e= sum(r, a(r,s)*p(r)) + v(s)*(q(s)/f(s))**0.2; ed(s).. d(s) =e= f(s)*p(s)**(-0.8);
q.l(s) = f(s); p.l(s) = 1; d.l(s) = f(s); q.lo(s) = 1; p.lo(s) = 0.01; Model ge /eq,ep,ed/; solve ge using cns;
Scalar rich, worst; worst = smax(s, abs(q.l(s) - sum(r, a(s,r)*q.l(r)) - d.l(s))); abort$(worst > 1e-5) worst; rich = sum(s, p.l(s)*d.l(s)); display rich, z.l;
