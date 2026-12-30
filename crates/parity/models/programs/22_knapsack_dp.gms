$title Dynamic programming, knapsack and an IP check
Set it /a1*a7/, w /0*30/, keep(it,w); Alias(w,ww);
Parameter wt(it) /a1 5, a2 7, a3 4, a4 9, a5 11, a6 3, a7 8/, val(it) /a1 10,a2 13,a3 7,a4 18,a5 22,a6 4,a7 15/, best(w), nb(w), v(it,w);
best(w) = 0;
loop(it,
  nb(w) = max(best(w), (best(w-wt(it)) + val(it))$(ord(w) > wt(it)));
  keep(it,w) = nb(w) > best(w);
  best(w) = nb(w); v(it,w) = nb(w);
);
display best, keep; option v:0:1:1; display v;
Set sel(it); Scalar cur; cur = 30;
Scalar k; for(k = card(it) downto 1, loop(it$(ord(it) = k), if(sum(w$(w.val = cur), 1$keep(it,w)), sel(it) = yes; cur = cur - wt(it))));
display sel, cur;
Binary Variable x(it); Variable z; Equation o, c; o.. z =e= sum(it, val(it)*x(it)); c.. sum(it, wt(it)*x(it)) =l= 30;
Model ks /all/; ks.optcr = 0; solve ks using mip maximizing z; abort$(abs(z.l - best('30')) > 1e-6) 'DP and MIP differ', z.l;
x.prior(it) = ord(it); solve ks using mip maximizing z; display x.l, z.l;
set same(it); same(it) = (x.l(it) > 0.5) = 1$sel(it); display same;
