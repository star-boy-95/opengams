$title Joint production with activity analysis: which techniques run?
Sets a activities /corn, wheat, mill, bake, import/, c commodities /land, labor, grain, flour, bread/, fin(c) /bread/; Alias (c,cc);
Table io(c,a) 'input negative'
           corn   wheat   mill   bake   import
 land       -1     -1.2
 labor      -2     -1     -0.5   -1
 grain       3      2.5   -1.4
 flour                     1     -0.8     1
 bread                            1.1   -0.35 ;
Parameter e(c) /land 10, labor 30/, price(c), profit(a);
Positive Variable y(a); Variable w; Equation m(c); m(c).. e(c) + sum(a, io(c,a)*y(a)) =g= 0$(not fin(c)) + w$fin(c);
Model aa /m/; solve aa using lp max w; price(c) = -m.m(c); price(c) = price(c)/sum(fin, abs(price(fin))); profit(a) = sum(c, price(c)*io(c,a)); display y.l, price, profit;
Set runs(a), idle(a); runs(a) = y.l(a) > 1e-7; idle(a) = not runs(a); display runs, idle; abort$(smax(runs, abs(profit(runs))) > 1e-6) 'zero profit', profit;
* the same as a complementarity problem with a fixed endowment income
Positive Variable p(c), yy(a), inc; Equation zp(a), mk(c), ib; zp(a).. -sum(c, io(c,a)*p(c)) =g= 0; mk(c).. e(c) + sum(a, io(c,a)*yy(a)) =g= (inc/p(c))$fin(c); ib.. inc =e= sum(c, p(c)*e(c));
Model eq /zp.yy, mk.p, ib.inc/; p.l(c) = max(0.01, abs(price(c))); p.lo(fin) = 1e-3; yy.l(a) = y.l(a); p.fx('labor') = 1; inc.l = 30; solve eq using mcp; display yy.l, p.l, inc.l; Scalar dif; dif = inc.l/p.l('bread') - w.l; display dif;
