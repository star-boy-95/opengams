$title Unit commitment with minimum up time and start costs (MIP)
Set g /nuc,coal1,coal2,gas1,gas2/, h /h01*h12/; Alias(h,hh);
Table d(g,*)
         pmin  pmax  mc   sc    up
 nuc      400   500   5  2000   12
 coal1    150   300  25   800    4
 coal2    100   250  28   600    4
 gas1      40   150  50   150    2
 gas2      20    80  75    40    1 ;
Parameter load(h); load(h) = round(850 + 350*sin(3.14159*(ord(h)-3)/6));
Set win(g,h,hh); win(g,h,hh) = ord(hh) <= ord(h) and ord(hh) > ord(h) - d(g,'up');
Binary Variables on(g,h), st(g,h); Positive Variable p(g,h), ens(h); Variable tc;
Equations bal(h), mx(g,h), mn(g,h), start(g,h), minup(g,h), reserve(h), cost;
bal(h).. sum(g, p(g,h)) + ens(h) =e= load(h);
mx(g,h).. p(g,h) =l= d(g,'pmax')*on(g,h); mn(g,h).. p(g,h) =g= d(g,'pmin')*on(g,h);
start(g,h).. st(g,h) =g= on(g,h) - on(g,h-1);
minup(g,h).. sum(win(g,h,hh), st(g,hh)) =l= on(g,h);
reserve(h).. sum(g, d(g,'pmax')*on(g,h)) =g= 1.1*load(h);
cost.. tc =e= sum((g,h), d(g,'mc')*p(g,h) + d(g,'sc')*st(g,h)) + 3000*sum(h, ens(h));
Model uc /all/; option optcr = 0; uc.reslim = 60; solve uc using mip minimizing tc;
Parameter sched(g,h); sched(g,h) = round(on.l(g,h)); option sched:0; display load, sched, tc.l;
display uc.objest, uc.modelstat, uc.solvestat;
on.fx(g,h) = round(on.l(g,h)); st.fx(g,h) = round(st.l(g,h)); solve uc using rmip minimizing tc;
Parameter lmp(h), profit(g); lmp(h) = bal.m(h); profit(g) = sum(h, (lmp(h) - d(g,'mc'))*p.l(g,h) - d(g,'sc')*st.l(g,h)); display lmp, profit;
