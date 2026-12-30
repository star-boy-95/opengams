$title Leontief model with multipliers, price dual and linkages
Set s /s01 'Crops', s02 'Mining', s03 'Food products', s04 'Machinery', s05 'Trade, hotels', s06 "Other services"/;
Alias (s,r,q);
Table z(s,r) 'intermediate flows'
      s01  s02  s03  s04  s05  s06
s01   120    0  310    5   22    1
s02     4   33    9  140    0   12
s03    40    0   85    0   95   30
s04    25   60   12  410   18   77
s05    44   10   66  120   31   52
s06    12   19   41   99   88  240 ;
Parameter fd(s) 'final demand' /s01 210, s02 55, s03 480, s04 730, s05 610, s06 1220/
          x(s), a(s,r), id(s,r), leon(s,r), inverse(s,r), va(s), mult(s), emp(s) /s01 9, s02 2, s03 5, s04 7, s05 21, s06 25/;
x(s) = sum(r, z(s,r)) + fd(s);
a(s,r)$x(r) = z(s,r)/x(r);
id(s,s) = 1;
leon(s,r) = id(s,r) - a(s,r);
* Gauss-Jordan elimination
Parameter work(s,r), piv, fac(s);
inverse(s,r) = id(s,r); work(s,r) = leon(s,r);
loop(q,
  piv = work(q,q);
  abort$(abs(piv) < 1e-9) 'singular', piv;
  work(q,r) = work(q,r)/piv;  inverse(q,r) = inverse(q,r)/piv;
  fac(s)$(not sameas(s,q)) = work(s,q);
  fac(q) = 0;
  work(s,r)$fac(s) = work(s,r) - fac(s)*work(q,r);
  inverse(s,r)$fac(s) = inverse(s,r) - fac(s)*inverse(q,r);
);
Scalar err 'check of the inverse';
err = smax((s,r), abs(sum(q, leon(s,q)*inverse(q,r)) - id(s,r)));
abort$(err > 1e-10) err;
mult(r) = sum(s, inverse(s,r));
va(s) = 1 - sum(r, a(r,s));
Parameter link(s,*) 'linkages';
link(s,'back') = mult(s)/(sum(r, mult(r))/card(r));
link(s,'fwd')  = sum(r, inverse(s,r))/(sum((q,r), inverse(q,r))/card(s));
link(s,'emp')  = sum(r, emp(r)/x(r)*1000*inverse(r,s));
Set key(s) 'key sectors'; key(s) = link(s,'back') > 1 and link(s,'fwd') > 1;
option link:3, inverse:4:1:1, a:4;
display x, a, inverse, link, key;
* price model: a 10% wage rise in s06 only
Parameter dp(s); dp(r) = sum(s, 0.1*va(s)*inverse(s,r)$sameas(s,'s06'));
display dp;
* the same with a CNS
Variable xx(s); Equation bal(s); bal(s).. xx(s) =e= sum(r, a(s,r)*xx(r)) + fd(s)*1.05;
Model io /bal/; solve io using cns;
Parameter chk(s); chk(s) = round(xx.l(s) - 1.05*x(s), 6); display xx.l, chk;
Parameter order(s) 'rank by backward linkage';
order(s) = sum(r$(link(r,'back') >= link(s,'back')), 1); display order;
Parameter sorted(*,s); loop((q,s)$(order(s) = ord(q)), sorted(q,s) = link(s,'back')); display sorted;
