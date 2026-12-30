$title Plant location with economies of scale (MINLP), DNLP and RMINLP
Set i /a,b,c/, j /n,s/; Parameter f(i) /a 12, b 9, c 15/, d(j) /n 6, s 9/, cap /10/; Table t(i,j)
     n   s
 a   1   3
 b   2   2
 c   3   1 ;
Binary Variable y(i); Positive Variable x(i,j), q(i); Variable z;
Equations bal(i), dem(j), lim(i), ob; bal(i).. q(i) =e= sum(j, x(i,j)); dem(j).. sum(i, x(i,j)) =e= d(j); lim(i).. q(i) =l= cap*y(i);
ob.. z =e= sum(i, f(i)*y(i) + 0.2*sqr(q(i))) + sum((i,j), t(i,j)*x(i,j));
Model loc /all/; loc.optcr = 0; q.up(i) = cap; x.up(i,j) = cap;
solve loc using rminlp min z; Scalar zr; zr = z.l; solve loc using minlp min z; display zr, z.l, y.l, q.l; solve loc using miqcp min z; display z.l;
abort$(zr > z.l + 1e-5) 'relaxation';
Variable u, w; Equation e1; e1.. w =e= abs(u - 2) + max(0, u - 5) + 0.1*sqr(u); Model dn /e1/; dn.iterlim = 300; u.lo = -10; u.up = 10; u.l = 1; solve dn using dnlp min w; display u.l, w.l;
